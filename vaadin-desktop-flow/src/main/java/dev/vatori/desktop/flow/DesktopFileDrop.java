package dev.vatori.desktop.flow;

import com.vaadin.flow.component.Component;
import com.vaadin.flow.component.UI;
import com.vaadin.flow.component.UIDetachedException;
import com.vaadin.flow.shared.Registration;
import dev.vatori.desktop.Desktop;
import dev.vatori.desktop.DesktopFileReadGrant;

import java.util.List;
import java.util.Objects;
import java.util.function.Consumer;

/** Native file drops for the Flow window containing an attached component. */
public final class DesktopFileDrop {
    private DesktopFileDrop() {}

    /**
     * Registers one receiver for the containing window while {@code owner} is attached.
     * Files are delivered with the owning UI session locked. The receiver owns the grants
     * after returning normally and must close them after use. The returned registration
     * permanently removes the receiver. Register and remove it under the UI session lock.
     *
     * @throws IllegalStateException if the host rejects the subscription on attachment
     */
    public static Registration listen(Component owner, Consumer<List<DesktopFileReadGrant>> receiver) {
        Objects.requireNonNull(owner, "owner");
        Objects.requireNonNull(receiver, "receiver");
        class Binding {
            Object lifetime;
            Runnable unsubscribe;

            void attach(UI ui) {
                if (unsubscribe != null) {
                    return;
                }
                Object token = new Object();
                lifetime = token;
                unsubscribe = Desktop.current().nativeBridge().captureCapabilityContext()
                        .subscribeFileDrops((files, active) -> {
                            try {
                                ui.accessSynchronously(() -> {
                                    if (lifetime == token && active.getAsBoolean() && owner.getUI().orElse(null) == ui) {
                                        receiver.accept(files);
                                    } else {
                                        files.forEach(DesktopFileReadGrant::close);
                                    }
                                });
                            } catch (UIDetachedException detached) {
                                files.forEach(DesktopFileReadGrant::close);
                            }
                        });
            }

            void detach() {
                lifetime = null;
                if (unsubscribe != null) {
                    Runnable remove = unsubscribe;
                    unsubscribe = null;
                    remove.run();
                }
            }
        }
        Binding binding = new Binding();
        owner.getUI().ifPresent(binding::attach);
        Registration attach = owner.addAttachListener(event -> binding.attach(event.getUI()));
        Registration detach = owner.addDetachListener(event -> binding.detach());
        return () -> {
            attach.remove();
            detach.remove();
            binding.detach();
        };
    }
}
