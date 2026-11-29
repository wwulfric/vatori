package dev.vatori.desktop.flow.ipc;

import com.vaadin.flow.component.ComponentUtil;
import com.vaadin.flow.component.DetachEvent;
import com.vaadin.flow.component.UI;
import dev.vatori.desktop.DesktopApplication;
import dev.vatori.desktop.DesktopContext;
import dev.vatori.desktop.DesktopContextHolder;
import dev.vatori.desktop.DesktopFileReadGrant;
import dev.vatori.desktop.NativeBridge;
import dev.vatori.desktop.flow.DesktopFileDrop;
import dev.vatori.desktop.ipc.SidecarWire;
import java.io.OutputStream;
import java.io.PrintStream;
import java.net.URI;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.BooleanSupplier;

final class FileDropScopeSmoke {
    static void verify() {
        FlowIpcScope main = new FlowIpcScope("main", "session-main", "main");
        FlowIpcScope secondary = new FlowIpcScope("secondary", "session-two", "secondary");
        var commands = new ArrayList<SidecarInboundEnvelope>();
        var current = new AtomicReference<SidecarNativeBridge>();
        var output = new PrintStream(OutputStream.nullOutputStream()) {
            @Override
            public void println(String frame) {
                var command = SidecarInboundEnvelope.parse(frame.substring(SidecarWire.PREFIX.length()));
                commands.add(command);
                var scope = FlowIpcScope.from(command, main.sessionId(), main.uiId());
                var subscriptionId = command.stringMap("args").get("subscriptionId");
                current.get().complete(scope, SidecarInboundEnvelope.parse("""
                        {"version":1,"type":"capabilityResult","correlationId":"%s",
                         "payload":{"success":true,"released":true,"subscriptionId":"%s","subscribed":%s}}
                        """.formatted(command.correlationId(), subscriptionId,
                        "fileDrop.subscribe".equals(command.string("command")))));
            }
        };
        try (var bridge = new SidecarNativeBridge(new SidecarOutput(output, "", main), main)) {
            current.set(bridge);
            var owner = bridge.captureCapabilityContext();
            bridge.registerScope(secondary);
            var received = new ArrayList<DesktopFileReadGrant>();
            AtomicReference<BooleanSupplier> lifetime = new AtomicReference<>();
            var remove = owner.subscribeFileDrops((files, active) -> {
                received.addAll(files);
                lifetime.set(active);
            });
            String id = commands.getLast().stringMap("args").get("subscriptionId");
            var file = Map.of("grantId", UUID.randomUUID().toString(), "filename", "chosen.txt",
                    "maxReadBytes", 8192, "byteCount", 4);
            Map<String, Object> event = Map.of("subscriptionId", id, "files", List.of(file));
            bridge.deliverFileDrop(secondary, event);
            require(received.isEmpty() && "fileGrant.release".equals(commands.getLast().string("command"))
                    && "secondary".equals(commands.getLast().windowId()));
            bridge.deliverFileDrop(main, event);
            require(received.size() == 1 && received.getFirst().filename().equals("chosen.txt"));
            require(received.getFirst().byteCount() == 4 && lifetime.get().getAsBoolean());
            remove.run();
            remove.run();
            require(!lifetime.get().getAsBoolean() && commands.size() == 3);
            received.getFirst().close();
            require("main".equals(commands.getLast().windowId()));
            bridge.deliverFileDrop(main, event);
            require(received.size() == 1 && commands.size() == 5);

            var removeFailing = owner.subscribeFileDrops((files, active) -> { throw new IllegalStateException("listener failed"); });
            String next = commands.getLast().stringMap("args").get("subscriptionId");
            try {
                bridge.deliverFileDrop(main, Map.of("subscriptionId", next, "files", List.of(file)));
                throw new AssertionError("Drop listener failure lost");
            } catch (IllegalStateException expected) {
                require("listener failed".equals(expected.getMessage()));
                require("fileGrant.release".equals(commands.getLast().string("command")));
            }
            removeFailing.run();
            verifyDocumentRetirement(bridge, owner, main, commands);
            int before = commands.size();
            bridge.closeScope(main);
            bridge.deliverFileDrop(main, event);
            require(commands.size() == before);
        }
    }

    private static void verifyDocumentRetirement(SidecarNativeBridge bridge, NativeBridge owner,
            FlowIpcScope scope, List<SidecarInboundEnvelope> commands) {
        var previous = DesktopContextHolder.optional();
        DesktopContextHolder.set(new DesktopContext(DesktopApplication.builder("Drop").build(),
                URI.create("vatori-app://app/"), owner, Map.of()));
        try {
            UI previousPage = new UI();
            UI nextPage = new UI();
            var previousRegistration = DesktopFileDrop.listen(previousPage,
                    files -> { throw new AssertionError("Retired component received a drop"); });
            String previousId = commands.getLast().stringMap("args").get("subscriptionId");
            bridge.retireFileDrop(scope, previousId);
            var nextRegistration = DesktopFileDrop.listen(nextPage, files -> {});
            String nextId = commands.getLast().stringMap("args").get("subscriptionId");
            require(!previousId.equals(nextId));
            var lateFile = Map.of("grantId", UUID.randomUUID().toString(), "filename", "late.txt",
                    "maxReadBytes", 8192, "byteCount", 4);
            bridge.deliverFileDrop(scope, Map.of("subscriptionId", previousId, "files", List.of(lateFile)));
            require("fileGrant.release".equals(commands.getLast().string("command")));
            int before = commands.size();
            bridge.retireFileDrop(scope, previousId);
            ComponentUtil.fireEvent(previousPage, new DetachEvent(previousPage));
            previousRegistration.remove();
            require(commands.size() == before);
            ComponentUtil.fireEvent(nextPage, new DetachEvent(nextPage));
            nextRegistration.remove();
            require(commands.size() == before + 1 && "fileDrop.unsubscribe".equals(commands.getLast().string("command"))
                    && nextId.equals(commands.getLast().stringMap("args").get("subscriptionId")));
        } finally {
            if (previous.isPresent()) {
                DesktopContextHolder.set(previous.get());
            } else {
                DesktopContextHolder.clear();
            }
        }
    }

    private static void require(boolean condition) {
        if (!condition) {
            throw new AssertionError("File drop subscription, grant cleanup or window scope mismatch");
        }
    }
}
