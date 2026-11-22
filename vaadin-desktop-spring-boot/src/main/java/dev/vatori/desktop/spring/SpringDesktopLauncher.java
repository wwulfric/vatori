package dev.vatori.desktop.spring;

import com.vaadin.flow.di.Instantiator;
import com.vaadin.flow.spring.SpringInstantiator;
import dev.vatori.desktop.DesktopApplication;
import dev.vatori.desktop.flow.DesktopFlowApplication;
import dev.vatori.desktop.flow.DesktopLauncher;
import dev.vatori.desktop.flow.ipc.SidecarRuntime;
import dev.vatori.desktop.flow.ipc.SidecarTransport;
import org.springframework.boot.builder.SpringApplicationBuilder;
import org.springframework.context.ConfigurableApplicationContext;
import org.springframework.core.env.MapPropertySource;

import java.lang.reflect.Method;
import java.net.URI;
import java.util.List;
import java.util.Map;
import java.util.Objects;

/** Starts a desktop application with optional Spring Boot dependency injection or HTTP transport. */
public final class SpringDesktopLauncher {
    private SpringDesktopLauncher() {
    }

    public static void launch(
            Class<?> springBootApplicationClass,
            DesktopApplication application,
            String[] args) {
        Objects.requireNonNull(springBootApplicationClass, "springBootApplicationClass");
        Objects.requireNonNull(application, "application");
        switch (SidecarTransport.required()) {
            case FLOW_IPC -> launchFlow(springBootApplicationClass, application, args);
            case COMPATIBILITY_HTTP ->
                    launchCompatibility(springBootApplicationClass, application, args);
        }
    }

    private static void launchFlow(
            Class<?> springBootApplicationClass,
            DesktopApplication application,
            String[] args) {
        try (ConfigurableApplicationContext context =
                     SpringFlowApplication.start(springBootApplicationClass, args)) {
            List<Class<? extends com.vaadin.flow.component.Component>> routes =
                    SpringRouteResolver.resolve(springBootApplicationClass);
            DesktopFlowApplication flowApplication = DesktopFlowApplication
                    .builder(routes.getFirst())
                    .routes(routes)
                    .instantiatorFactory(service -> springInstantiator(context, service))
                    .build();
            DesktopLauncher.launch(application, flowApplication, args);
        }
    }

    private static Instantiator springInstantiator(
            ConfigurableApplicationContext context,
            com.vaadin.flow.server.VaadinService service) {
        List<Instantiator> configured = context.getBeansOfType(Instantiator.class)
                .values()
                .stream()
                .toList();
        if (configured.size() > 1) {
            throw new IllegalStateException("Multiple Spring Instantiator beans: " + configured);
        }
        return configured.isEmpty()
                ? new SpringInstantiator(service, context)
                : configured.getFirst();
    }

    private static void launchCompatibility(
            Class<?> springBootApplicationClass,
            DesktopApplication application,
            String[] args) {
        try (ConfigurableApplicationContext context = new SpringApplicationBuilder(
                springBootApplicationClass)
                .initializers(ctx -> ctx.getEnvironment().getPropertySources().addFirst(
                        new MapPropertySource("vatoriCompatibilityEndpoint", Map.of(
                                "server.address", "127.0.0.1", "server.port", "0"))))
                .properties(Map.of("vaadin.desktop.compatibility-mode", "true",
                        "vaadin.launch-browser", "false"))
                .run(args)) {
            URI applicationUri = URI.create("http://127.0.0.1:" + resolvePort(context) + "/");
            SidecarRuntime.runCompatibility(application, applicationUri, args);
        }
    }

    private static int resolvePort(ConfigurableApplicationContext context) {
        try {
            Method getWebServer = context.getClass().getMethod("getWebServer");
            Object webServer = getWebServer.invoke(context);
            Method getPort = webServer.getClass().getMethod("getPort");
            return ((Number) getPort.invoke(webServer)).intValue();
        } catch (ReflectiveOperationException error) {
            throw new IllegalStateException(
                    "Unable to resolve embedded web server port.", error);
        }
    }
}
