package dev.vatori.smoke;

import com.vaadin.flow.server.ServiceInitEvent;
import com.vaadin.flow.server.VaadinServiceInitListener;
import org.springframework.stereotype.Component;

/** Installed only in the disposable public CLI acceptance application. */
@Component
public final class CompatibilityPageProbe implements VaadinServiceInitListener {
    @Override
    public void serviceInit(ServiceInitEvent event) {
        event.getSource().addUIInitListener(init -> init.getUI().getPage().executeJs("""
                return new Promise(resolve => {
                    let clicked = false;
                    const timer = setInterval(() => {
                        const status = document.querySelector('#ipc-status')?.textContent;
                        if (!clicked && status === 'Clicks: 0') {
                            clicked = true;
                            document.querySelector('#ipc-button').click();
                        }
                        if (status === 'Clicks: 1') {
                            clearInterval(timer);
                            resolve(location.hostname);
                        }
                    }, 100);
                });
                """).then(String.class, hostname ->
                System.err.println("Compatibility page completed native title command on " + hostname)));
    }
}
