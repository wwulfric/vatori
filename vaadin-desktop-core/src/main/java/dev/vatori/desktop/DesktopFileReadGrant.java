package dev.vatori.desktop;

import java.math.BigInteger;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.UUID;

/**
 * An owner-bound, read-only native file grant. The opaque grant identity is
 * intentionally not exposed by this API.
 */
public final class DesktopFileReadGrant implements AutoCloseable {
    private final NativeBridge nativeBridge;
    private final String grantId;
    private final String filename;
    private final long byteCount;
    private final int maxReadBytes;
    private final boolean securityScoped;

    private boolean released;
    private DesktopCommandResult successfulReleaseResult;

    DesktopFileReadGrant(NativeBridge nativeBridge, String grantId,
            String filename, long byteCount, int maxReadBytes,
            boolean securityScoped) {
        this.nativeBridge = Objects.requireNonNull(nativeBridge, "nativeBridge");
        this.grantId = Objects.requireNonNull(grantId, "grantId");
        this.filename = Objects.requireNonNull(filename, "filename");
        this.byteCount = byteCount;
        this.maxReadBytes = maxReadBytes;
        this.securityScoped = securityScoped;
    }

    public String filename() {
        return filename;
    }

    /** Decodes native grant metadata and binds subsequent reads to its originating bridge. */
    public static Optional<DesktopFileReadGrant> fromNativeDescriptor(
            NativeBridge owner, Map<?, ?> descriptor, boolean securityScoped) {
        String id = canonicalUuid(descriptor.get("grantId"));
        String name = nonBlankString(descriptor.get("filename"));
        Long size = nonNegativeLong(descriptor.get("byteCount"));
        Integer limit = positiveInteger(descriptor.get("maxReadBytes"));
        if (id == null || name == null || size == null || limit == null) {
            return Optional.empty();
        }
        return Optional.of(new DesktopFileReadGrant(owner, id, name, size, limit, securityScoped));
    }

    public long byteCount() {
        return byteCount;
    }

    public int maxReadBytes() {
        return maxReadBytes;
    }

    public boolean securityScoped() {
        return securityScoped;
    }

    /**
     * Reads one host-bounded range. Validation and grant availability remain a
     * host responsibility, including after this handle has been released.
     */
    public DesktopFileReadResult read(long offset, int maxBytes) {
        DesktopCommandResult result = nativeBridge.invoke(new DesktopCommand(
                "fileGrant.read", Map.of(
                        "grantId", grantId,
                        "offset", offset,
                        "maxBytes", maxBytes)));
        return DesktopFileReadResult.from(result, offset, maxBytes,
                maxReadBytes);
    }

    /**
     * Releases this grant. After one successful host release, later calls are
     * settled locally as {@code ALREADY_RELEASED}.
     */
    public synchronized DesktopFileGrantReleaseResult release() {
        if (released) {
            return DesktopFileGrantReleaseResult.alreadyReleased(
                    successfulReleaseResult);
        }
        DesktopCommandResult commandResult = nativeBridge.invoke(
                new DesktopCommand("fileGrant.release",
                        Map.of("grantId", grantId)));
        DesktopFileGrantReleaseResult result =
                DesktopFileGrantReleaseResult.from(commandResult);
        if (result.outcome()
                == DesktopFileGrantReleaseResult.Outcome.RELEASED) {
            released = true;
            successfulReleaseResult = result.commandResult();
        }
        return result;
    }

    @Override
    public void close() {
        release();
    }

    private static String canonicalUuid(Object value) {
        if (!(value instanceof String text) || text.isBlank()) {
            return null;
        }
        try {
            UUID parsed = UUID.fromString(text);
            return parsed.toString().equalsIgnoreCase(text) ? text : null;
        } catch (IllegalArgumentException ignored) {
            return null;
        }
    }

    private static String nonBlankString(Object value) {
        return value instanceof String text && !text.isBlank() ? text : null;
    }

    private static Long nonNegativeLong(Object value) {
        Long exact = exactLong(value);
        return exact != null && exact >= 0 ? exact : null;
    }

    private static Integer positiveInteger(Object value) {
        Long exact = exactLong(value);
        return exact != null && exact > 0 && exact <= Integer.MAX_VALUE
                ? exact.intValue()
                : null;
    }

    private static Long exactLong(Object value) {
        if (value instanceof Byte || value instanceof Short
                || value instanceof Integer || value instanceof Long) {
            return ((Number) value).longValue();
        }
        if (value instanceof BigInteger integer
                && integer.bitLength() < Long.SIZE) {
            return integer.longValue();
        }
        return null;
    }
}
