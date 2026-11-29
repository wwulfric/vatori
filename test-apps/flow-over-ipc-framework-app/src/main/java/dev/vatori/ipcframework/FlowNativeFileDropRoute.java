package dev.vatori.ipcframework;

import com.vaadin.flow.component.button.Button;
import com.vaadin.flow.component.html.Span;
import com.vaadin.flow.component.orderedlayout.VerticalLayout;
import com.vaadin.flow.router.Route;
import com.vaadin.flow.shared.Registration;
import dev.vatori.desktop.DesktopFileReadGrant;
import dev.vatori.desktop.DesktopFileReadResult;
import dev.vatori.desktop.flow.DesktopFileDrop;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.List;

@Route("flow-native-file-drop")
public final class FlowNativeFileDropRoute extends VerticalLayout {
    private final Span subscription = new Span("inactive");
    private final Span receipt = new Span("none");
    private Registration registration;
    private int deliveries;
    private DesktopFileReadGrant retained;
    private boolean retainNext;

    public FlowNativeFileDropRoute() {
        Span destination = new Span("Drop files in this window");
        destination.setId("native-drop-surface");
        destination.getStyle().set("padding", "1em");
        subscription.setId("native-drop-subscription");
        receipt.setId("native-drop-receipt");
        Button subscribe = new Button("Listen for files", event -> {
            if (registration == null) {
                try {
                    registration = DesktopFileDrop.listen(this, this::receive);
                    subscription.setText("active");
                } catch (IllegalStateException error) {
                    subscription.setText("rejected");
                }
            }
        });
        subscribe.setId("native-drop-listen");
        Button unsubscribe = new Button("Stop listening", event -> {
            if (registration != null) {
                registration.remove();
                registration = null;
                subscription.setText("inactive");
            }
        });
        unsubscribe.setId("native-drop-stop");
        Button hold = new Button("Keep the next file open", event -> {
            retainNext = true;
            receipt.setText("waiting to retain");
        });
        hold.setId("native-drop-hold");
        Button read = new Button("Read and release retained file", event -> {
            if (retained != null) {
                receipt.setText(inspect(retained));
                retained = null;
            }
        });
        read.setId("native-drop-read");
        add(subscribe, unsubscribe, hold, read, destination, subscription, receipt, new FlowDndRoute());
    }

    private void receive(List<DesktopFileReadGrant> files) {
        List<String> results = new ArrayList<>();
        for (DesktopFileReadGrant file : files) {
            if (retainNext && retained == null) {
                retainNext = false;
                retained = file;
                results.add("retained " + file.filename());
            } else {
                results.add(inspect(file));
            }
        }
        receipt.setText(++deliveries + " | " + String.join(" | ", results));
    }

    private static String inspect(DesktopFileReadGrant file) {
        try (file) {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            long offset = 0;
            int reads = 0;
            while (true) {
                DesktopFileReadResult chunk = file.read(offset, file.maxReadBytes());
                if (chunk.outcome() != DesktopFileReadResult.Outcome.DATA
                        && chunk.outcome() != DesktopFileReadResult.Outcome.END_OF_FILE) {
                    return "read " + chunk.outcome();
                }
                byte[] data = chunk.bytes();
                if (chunk.offset() != offset || chunk.nextOffset() != offset + data.length
                        || (!chunk.endOfFile() && data.length == 0)) {
                    return "invalid range";
                }
                digest.update(data);
                offset = chunk.nextOffset();
                reads++;
                if (chunk.endOfFile()) {
                    break;
                }
            }
            return file.filename() + " " + file.byteCount() + " " + offset + " " + reads + " "
                    + HexFormat.of().formatHex(digest.digest()) + " " + file.release().outcome()
                    + " " + file.read(0, 1).outcome();
        } catch (NoSuchAlgorithmException error) {
            throw new IllegalStateException(error);
        }
    }
}
