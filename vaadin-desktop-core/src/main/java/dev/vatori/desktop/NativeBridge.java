package dev.vatori.desktop;

import java.util.List;
import java.util.function.BiConsumer;
import java.util.function.BooleanSupplier;

public interface NativeBridge {
    DesktopCommandResult invoke(DesktopCommand command);

    /**
     * Captures the native capability invocation context that is current for the
     * caller. Scoped Flow bridges capture this while a Flow listener or
     * {@code UI.access} callback is current. Bridges without scoped invocation
     * semantics remain compatible by returning themselves.
     *
     * @return a bridge that preserves the caller's capability context
     */
    default NativeBridge captureCapabilityContext() {
        return this;
    }

    /**
     * Registers a window-scoped native file drop receiver. Check the supplied lifetime
     * after acquiring the UI lock. Returns the action to remove the subscription.
     */
    default Runnable subscribeFileDrops(BiConsumer<List<DesktopFileReadGrant>, BooleanSupplier> receiver) {
        throw new IllegalStateException("This native bridge does not support file drops");
    }
}
