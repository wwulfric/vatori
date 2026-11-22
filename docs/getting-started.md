# Getting Started

## Requirements

- JDK 21+
- Maven 3.9+
- macOS with `/usr/bin/swiftc`, or Linux with GTK 4.10+, WebKitGTK 6.0, system PyGObject and uv

Set `JAVA_HOME` to your JDK and make `java`, `javac`, and `mvn` available on
`PATH`. Repository commands use `.m2/repository` as the local Maven cache.

## Run Pure Flow

```bash
bash bin/vaadin-desktop dev examples/counter-app
```

The Java CLI builds one runnable sidecar JAR and the standard Vaadin production
webapp, stages them with the platform host, and launches it. System WebView
requests and push cross `VFIPC ` framing opaquely. Vaadin's standard client owns
bootstrap, UIDL and rendering.

The command remains attached to the native host. Closing the final window
returns zero. Fatal host or sidecar startup failures return nonzero. Linux
`dev` writes diagnostics to the terminal. The macOS host logs are under
`.build/native-hosts/macos`.

## Run a standalone Maven application

For a single-module pure Flow application in a separate checkout, install the
framework artifacts from the same vatori revision as the CLI. Run this once
from the vatori checkout and repeat it when updating the framework:

```bash
export VATORI_HOME="$PWD"
export MAVEN_REPO="$VATORI_HOME/.m2/repository"
mvn -Dmaven.repo.local="$MAVEN_REPO" -pl vaadin-desktop-flow -am -DskipTests install
```

The application can use its own group, artifact and version. To adapt the
counter example, copy its `src`, `pom.xml` and `desktop-capabilities.json`
into the application repository. In its POM, use the installed
`dev.vatori:vaadin-desktop-parent:0.1.0-SNAPSHOT` with `<relativePath/>`.
Set the `dev.vatori:vaadin-desktop-flow` dependency version to
`0.1.0-SNAPSHOT` explicitly. The parent manages the Vaadin component versions
and Shade configuration. Keep the Shade plugin declaration and set
`vaadin.desktop.main-class` to the application's entry point.

From the application directory, pass its absolute path to the checkout's CLI:

```bash
bash "$VATORI_HOME/bin/vaadin-desktop" dev "$PWD"
# After closing the window:
bash "$VATORI_HOME/bin/vaadin-desktop" package "$PWD"
```

On Linux run `./launch` inside the printed package directory. On macOS open
the printed `.app`. The standalone workflow has real-window validation on
Linux with GTK 4 and WebKitGTK 6.0. macOS uses the same Maven build path and
still needs standalone native validation. These commands consume a locally
installed snapshot and require the matching framework checkout for its CLI
and host builder. The supported standalone commands are `dev` and `package`.

## Run With Frontend HMR

```bash
bash bin/vaadin-desktop dev-vite examples/counter-app
```

The CLI prepares the standard Vaadin Vite workspace, starts Vite on a random
loopback port and keeps it alive with the native host. Vite serves frontend
modules and HMR only; Flow browser requests and push still cross opaque IPC.
Stopping the app also stops Vite. The CLI preserves application sources, editable
frontend configuration and package-manager caches. It cleans its temporary build
POM and an unchanged, newly generated `vite.generated.ts` when the workspace is idle.
The CLI consumes the
building Maven session's selected effective reactor model, so active-profile
modules, effective compile source/resource roots, local POMs and root `.mvn`
configuration trigger a rebuild. Build-configuration changes also refresh the
standard Vaadin Vite workspace. Roots introduced only by lifecycle plugins
after Maven's projects-read phase are not yet observed. A failed build keeps the
current Java process
running; a successful build atomically stages the new JAR, replaces the sidecar
and reloads the retained native window with a fresh Flow session. The last ready
JAR remains available until the candidate reaches `ready`; candidate startup,
early-exit or readiness failure restores that JAR and reloads the same window
through the stable runtime.

This is rebuild-driven process replacement. It does not preserve process-local
UI state and does not provide JVM in-place class hot replacement or the complete
upstream Servlet-based DevTools server lifecycle.

## Create A Pure Flow Application

Depend on `vaadin-desktop-flow`, `flow-html-components` and the component modules
the application actually uses. Do not add Spring or `vaadin-dev` to the default
runtime. The application build must produce exactly one JAR with `Main-Class`;
repository examples use Maven Shade for this contract.

```java
public class MyDesktopApp {
    public static void main(String[] args) {
        DesktopLauncher.launch(
                DesktopApplication.builder("My App")
                        .mainWindow(DesktopWindow.builder("main")
                                .title("My App")
                                .size(1000, 720)
                                .build())
                        .build(),
                DesktopFlowApplication.builder(
                        MainView.class, DetailsView.class).build(),
                args);
    }
}
```

```java
@Route("")
public class MainView extends VerticalLayout {
    public MainView() {
        add(new Button("Click me", event -> add(new Span("Clicked"))));
    }
}
```

Routes are explicit, exactly one route is rooted at `""`, and the default
instantiator requires constructible route classes. Applications needing another
DI mechanism can provide an `InstantiatorFactory`.

## Use Spring Boot

Add `vaadin-desktop-spring-boot` and use `SpringDesktopLauncher` when Spring DI,
Spring route scanning or a Servlet web application is required:

```java
@SpringBootApplication
public class SpringDesktopApp {
    public static void main(String[] args) {
        SpringDesktopLauncher.launch(
                SpringDesktopApp.class,
                DesktopApplication.builder("Spring App").build(),
                args);
    }
}
```

Spring applications support these commands:

```bash
bash bin/vaadin-desktop dev test-apps/vaadin-desktop-smoke-app
bash bin/vaadin-desktop dev-vite test-apps/vaadin-desktop-smoke-app
bash bin/vaadin-desktop dev-compat test-apps/vaadin-desktop-smoke-app
```

`dev-compat` builds the production frontend, then loads it from a random loopback
URL through Spring. It preserves Servlet filters, web security and WebSocket
behavior. Pure Flow launchers reject this transport.

## Package

```bash
bash bin/vaadin-desktop package examples/counter-app
```

On macOS the CLI prints the path to a fresh `VaadinDesktopHost.app` under
`.build/native-hosts/macos` for each invocation.
On Linux the CLI prints a staged directory under `.build/native-hosts/linux`.
Run its `launch` executable to open the application. The bundle contains
`Sidecar/application.jar`, `FlowWebApp`, the capability manifest and
`VatoriHost.json`; it does not depend on the source repository after staging.
Embedded JREs, installer signing and notarization are not complete.

For a Linux application menu entry, move the packaged directory to its final
location and run `./install-desktop-entry` inside it. This links the bundled
`.desktop` file and PNG icon into the current user's XDG applications and
hicolor icon directories. Run the same command again after moving or replacing
the bundle. Packaging alone leaves the user's application menu untouched.
The menu uses the Maven project name (falling back to the artifact ID).

## Desktop file import

On Linux with the Flow IPC host, register one receiver on a component in the
window where the user will drop files. For example, a view constructor can
display the name and size of each dropped file:

```java
DesktopFileDrop.listen(this, files -> {
    for (DesktopFileReadGrant file : files) {
        try (file) {
            add(new Span(file.filename() + " (" + file.byteCount() + " bytes)"));
        }
    }
});
```

Import `dev.vatori.desktop.flow.DesktopFileDrop` and
`dev.vatori.desktop.DesktopFileReadGrant`. Grant the receiving window
`fileDrop.subscribe`, `fileDrop.unsubscribe`, `fileGrant.read` and
`fileGrant.release` in `desktop-capabilities.json`. A registration made in the
constructor activates on attach and pauses on detach. Calling the returned
`Registration.remove()` under the UI lock removes it permanently. An
unsupported host, denied registration or duplicate receiver raises
`IllegalStateException` when the component tries to subscribe.

The window accepts batches of local regular files. A directory or unreadable
file rejects the entire batch. The grant exposes the basename and byte count.
The callback runs under the Vaadin UI lock. To import content, read bounded
chunks with `file.read(offset, file.maxReadBytes())`. Check each result's
`outcome()` and advance using `nextOffset()` until `endOfFile()`. For a large
file, hand the grant to a worker and close it there when finished. The host
revokes outstanding grants when their window closes or the sidecar changes.

## Application Branding And Resources

Application-owned desktop assets use this optional layout:

```text
src/main/desktop/
  resources/                 common bundle resources
  macos/
    AppIcon.icns             macOS application icon
    resources/               macOS-specific bundle resources
  linux/
    AppIcon.png              optional 256×256 PNG application icon
    resources/               Linux-specific bundle resources
```

The macOS builder uses `AppIcon.icns` when present and otherwise falls back to
the vatori icon. It copies common resources first and macOS resources second to
`Contents/Resources/Application`, so a platform-specific file can override a
common file with the same relative path. Resource trees must be self-contained
and cannot contain symlinks.

Linux packages use the project's Linux PNG when present and the vatori icon
otherwise. Both the menu entry and GTK window use the same icon name.

These files are native bundle resources, distinct from Java classpath files in
`src/main/resources` and Vaadin frontend resources. Access a bundled file after
the desktop context is available:

```java
Path license = Desktop.current().resources().resolve("licenses/license.txt");
try (InputStream input = Desktop.current().resources().open("models/model.bin")) {
    // Read the packaged application resource.
}
```

`DesktopResources` rejects absolute paths and traversal. Bundle resources are
read-only application inputs; mutable application data belongs in an OS-owned
application support directory instead.

## Verify

```bash
bash bin/verify-smoke
```

See `docs/acceptance-tools.md` for explicit real-window automation.
