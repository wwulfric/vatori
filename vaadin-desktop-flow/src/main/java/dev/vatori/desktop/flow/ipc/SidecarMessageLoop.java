package dev.vatori.desktop.flow.ipc;

import dev.vatori.desktop.ipc.SidecarWire;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.Consumer;

/** Owns the only stdin reader for a Java sidecar process. */
final class SidecarMessageLoop {
    private final BufferedReader reader;
    private final SidecarOutput output;
    private final SidecarNativeBridge nativeBridge;
    private final FlowIpcScope defaultScope;
    private final Map<String, Handler> handlers = new LinkedHashMap<>();
    private final Object handlerLaneLock = new Object();
    private final Map<LaneKey, WindowHandlerLane> handlerLanes = new HashMap<>();
    // The stdin reader is the sole owner. Exact tombstones live until loop exit.
    private final Set<FlowIpcScope> retiredScopes = new HashSet<>();
    private final AtomicLong handlerLaneSequence = new AtomicLong();
    private Consumer<FlowIpcScope> windowClosedHandler = ignored -> {
    };
    private boolean handlerLanesClosed;
    private volatile boolean shutdownRequested;

    SidecarMessageLoop(
            SidecarOutput output,
            SidecarNativeBridge nativeBridge,
            FlowIpcScope defaultScope) {
        this(new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8)),
                output, nativeBridge, defaultScope);
    }

    SidecarMessageLoop(
            BufferedReader reader,
            SidecarOutput output,
            SidecarNativeBridge nativeBridge,
            FlowIpcScope defaultScope) {
        this.reader = Objects.requireNonNull(reader, "reader");
        this.output = Objects.requireNonNull(output, "output");
        this.nativeBridge = Objects.requireNonNull(nativeBridge, "nativeBridge");
        this.defaultScope = Objects.requireNonNull(defaultScope, "defaultScope");
    }

    void register(String type, Handler handler) {
        if (handlers.putIfAbsent(type, handler) != null) {
            throw new IllegalArgumentException("Duplicate sidecar handler for " + type);
        }
    }

    void onWindowClosed(Consumer<FlowIpcScope> handler) {
        windowClosedHandler = Objects.requireNonNull(handler, "handler");
    }

    void requestShutdown() {
        shutdownRequested = true;
        try {
            reader.close();
        } catch (IOException ignored) {
            // Closing the reader is only used to unblock the terminating loop.
        }
    }

    void run() {
        try {
            String line;
            while (!shutdownRequested && (line = reader.readLine()) != null) {
                if (line.startsWith(SidecarWire.PREFIX)) {
                    handle(line.substring(SidecarWire.PREFIX.length()));
                } else if (!line.isBlank()) {
                    output.sendError(defaultScope, "protocolFraming",
                            "Sidecar input must start with '" + SidecarWire.PREFIX + "'",
                            null, null);
                    requestShutdown();
                }
            }
        } catch (IOException error) {
            if (!shutdownRequested) {
                output.sendError(defaultScope, "io",
                        "Unable to read sidecar stdin: " + error.getMessage(), null, null);
            }
        } finally {
            nativeBridge.close();
            shutdownHandlerLanes();
        }
    }

    private void handle(String json) {
        String id = null;
        String correlationId = null;
        FlowIpcScope scope = defaultScope;
        try {
            SidecarInboundEnvelope envelope = SidecarInboundEnvelope.parse(json);
            String type = Objects.requireNonNullElse(envelope.type(), "");
            id = envelope.id();
            correlationId = envelope.correlationId();
            scope = FlowIpcScope.from(
                    envelope, defaultScope.sessionId(), defaultScope.uiId());
            if ("shutdown".equals(type)) {
                requestShutdown();
                return;
            }
            if (retiredScopes.contains(scope)) {
                return;
            }
            switch (type) {
                case "capabilityResult" -> nativeBridge.complete(scope, envelope);
                // Revoke immediately, including receivers waiting for the UI lock
                // on a window handler lane when WebKit replaced their document.
                case "fileDropRetired" -> nativeBridge.retireFileDrop(scope, envelope.string("subscriptionId"));
                case "windowClosed" -> {
                    retiredScopes.add(scope);
                    nativeBridge.closeScope(scope);
                    FlowIpcScope handlerScope = scope;
                    String handlerId = id;
                    String handlerCorrelationId = correlationId;
                    dispatchHandler(new LaneKey(scope.windowId(), false), true, () -> invokeHandler(
                                    (ignoredScope, ignoredEnvelope, ignoredId,
                                            ignoredCorrelationId) ->
                                            windowClosedHandler.accept(handlerScope),
                                    handlerScope,
                                    envelope,
                                    handlerId,
                                    handlerCorrelationId));
                }
                default -> {
                    Handler handler = handlers.get(type);
                    if (handler == null) {
                        output.sendError(scope, "unsupportedTransport",
                                "Unsupported sidecar message: " + type,
                                id, correlationId);
                    } else {
                        FlowIpcScope handlerScope = scope;
                        String handlerId = id;
                        String handlerCorrelationId = correlationId;
                        // Drop listeners may wait for a session lock held by a request
                        // still consuming stream chunks on the transport lane.
                        boolean fileDrop = type.equals("fileDrop");
                        dispatchHandler(new LaneKey(scope.windowId(), fileDrop), fileDrop, () -> invokeHandler(
                                        handler,
                                        handlerScope,
                                        envelope,
                                        handlerId,
                                        handlerCorrelationId));
                    }
                }
            }
        } catch (SidecarProtocolException error) {
            output.sendError(scope, "protocolVersion", error.getMessage(), id, correlationId);
            requestShutdown();
        } catch (SecurityException error) {
            output.sendError(scope, "invalidScope", error.getMessage(), id, correlationId);
        } catch (IllegalArgumentException | IllegalStateException error) {
            output.sendError(scope, "invalidClientState", error.getMessage(), id, correlationId);
        } catch (RuntimeException error) {
            error.printStackTrace(System.err);
            output.sendError(scope, "runtime",
                    Objects.requireNonNullElse(error.getMessage(), error.toString()),
                    id, correlationId);
        }
    }

    private void dispatchHandler(
            LaneKey key,
            boolean retireLaneWhenIdle,
            Runnable task) {
        WindowHandlerLane lane;
        synchronized (handlerLaneLock) {
            if (handlerLanesClosed) {
                throw new IllegalStateException(
                        "Sidecar handler lanes are closed");
            }
            lane = handlerLanes.computeIfAbsent(
                    key, ignored -> newHandlerLane());
            lane.pendingTasks++;
            lane.executor.execute(() -> {
                try {
                    task.run();
                } finally {
                    finishHandlerTask(
                            key, lane, retireLaneWhenIdle);
                }
            });
        }
    }

    private WindowHandlerLane newHandlerLane() {
        long sequence = handlerLaneSequence.incrementAndGet();
        ExecutorService executor = Executors.newSingleThreadExecutor(runnable -> {
            Thread thread = new Thread(
                    runnable,
                    "vaadin-desktop-sidecar-window-handler-" + sequence);
            thread.setDaemon(true);
            return thread;
        });
        return new WindowHandlerLane(executor);
    }

    private void finishHandlerTask(
            LaneKey key,
            WindowHandlerLane lane,
            boolean retireLaneWhenIdle) {
        boolean shutdown = false;
        synchronized (handlerLaneLock) {
            lane.pendingTasks--;
            if (retireLaneWhenIdle) {
                lane.retireWhenIdle = true;
            }
            if (lane.pendingTasks == 0 && lane.retireWhenIdle
                    && handlerLanes.remove(key, lane)) {
                shutdown = true;
            }
        }
        if (shutdown) {
            lane.executor.shutdown();
        }
    }

    private void shutdownHandlerLanes() {
        List<WindowHandlerLane> lanes;
        synchronized (handlerLaneLock) {
            handlerLanesClosed = true;
            lanes = new ArrayList<>(handlerLanes.values());
        }
        lanes.forEach(lane -> lane.executor.shutdown());
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
        boolean interrupted = false;
        for (WindowHandlerLane lane : lanes) {
            long remaining = deadline - System.nanoTime();
            if (remaining <= 0) {
                lane.executor.shutdownNow();
                continue;
            }
            try {
                if (!lane.executor.awaitTermination(
                        remaining, TimeUnit.NANOSECONDS)) {
                    lane.executor.shutdownNow();
                }
            } catch (InterruptedException error) {
                interrupted = true;
                lane.executor.shutdownNow();
            }
        }
        synchronized (handlerLaneLock) {
            handlerLanes.clear();
        }
        if (interrupted) {
            Thread.currentThread().interrupt();
        }
    }

    private void invokeHandler(
            Handler handler,
            FlowIpcScope scope,
            SidecarInboundEnvelope envelope,
            String id,
            String correlationId) {
        try {
            handler.handle(scope, envelope, id, correlationId);
        } catch (SecurityException error) {
            output.sendError(scope, "invalidScope", error.getMessage(), id, correlationId);
        } catch (IllegalArgumentException | IllegalStateException error) {
            output.sendError(scope, "invalidClientState", error.getMessage(), id, correlationId);
        } catch (RuntimeException error) {
            error.printStackTrace(System.err);
            output.sendError(scope, "runtime",
                    Objects.requireNonNullElse(error.getMessage(), error.toString()),
                    id, correlationId);
        }
    }

    @FunctionalInterface
    interface Handler {
        void handle(
                FlowIpcScope scope,
                SidecarInboundEnvelope envelope,
                String id,
                String correlationId);
    }

    private record LaneKey(String windowId, boolean fileDrop) {}

    private static final class WindowHandlerLane {
        private final ExecutorService executor;
        private int pendingTasks;
        private boolean retireWhenIdle;

        private WindowHandlerLane(ExecutorService executor) {
            this.executor = executor;
        }
    }
}
