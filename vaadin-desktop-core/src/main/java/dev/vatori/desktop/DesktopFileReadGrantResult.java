package dev.vatori.desktop;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;

/**
 * A normalized terminal outcome from
 * {@link DesktopFileDialog#openReadGrant(String)}.
 */
public final class DesktopFileReadGrantResult {
    public enum Outcome {
        INVALIDATED,
        DENIED,
        CANCELED,
        SELECTED,
        ERROR
    }

    private final Outcome outcome;
    private final Optional<DesktopFileReadGrant> grant;
    private final DesktopCommandResult commandResult;

    private DesktopFileReadGrantResult(Outcome outcome,
            Optional<DesktopFileReadGrant> grant,
            DesktopCommandResult commandResult) {
        this.outcome = Objects.requireNonNull(outcome, "outcome");
        this.grant = Objects.requireNonNull(grant, "grant");
        this.commandResult = Objects.requireNonNull(commandResult,
                "commandResult");
    }

    static DesktopFileReadGrantResult from(
            DesktopCommandResult commandResult, NativeBridge nativeBridge) {
        Objects.requireNonNull(commandResult, "commandResult");
        Objects.requireNonNull(nativeBridge, "nativeBridge");
        Map<String, Object> payload = commandResult.payload();
        DesktopCommandResult publicCommandResult = withoutGrantId(commandResult);

        if (Boolean.TRUE.equals(payload.get("operationInvalidated"))) {
            return result(Outcome.INVALIDATED, Optional.empty(),
                    publicCommandResult);
        }
        if ("denied".equals(payload.get("permissionDecision"))) {
            return result(Outcome.DENIED, Optional.empty(), publicCommandResult);
        }
        if (commandResult.success()
                && Boolean.TRUE.equals(payload.get("canceled"))) {
            return result(Outcome.CANCELED, Optional.empty(),
                    publicCommandResult);
        }
        if (commandResult.success()
                && Boolean.FALSE.equals(payload.get("canceled"))) {
            Object securityScoped = payload.get("securityScoped");
            if (securityScoped instanceof Boolean scoped) {
                var grant = DesktopFileReadGrant.fromNativeDescriptor(nativeBridge, payload, scoped);
                if (grant.isPresent()) {
                    return result(Outcome.SELECTED, grant, publicCommandResult);
                }
            }
        }
        return result(Outcome.ERROR, Optional.empty(), publicCommandResult);
    }

    public Outcome outcome() {
        return outcome;
    }

    public Optional<DesktopFileReadGrant> grant() {
        return grant;
    }

    public DesktopCommandResult commandResult() {
        return commandResult;
    }

    private static DesktopFileReadGrantResult result(Outcome outcome,
            Optional<DesktopFileReadGrant> grant,
            DesktopCommandResult commandResult) {
        return new DesktopFileReadGrantResult(outcome, grant, commandResult);
    }

    static DesktopCommandResult withoutGrantId(
            DesktopCommandResult commandResult) {
        if (!commandResult.payload().containsKey("grantId")) {
            return commandResult;
        }
        Map<String, Object> payload = new LinkedHashMap<>(
                commandResult.payload());
        payload.remove("grantId");
        return new DesktopCommandResult(commandResult.success(), payload,
                commandResult.error());
    }

}
