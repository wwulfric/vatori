package dev.vatori.desktop.cli;

import java.io.IOException;
import java.nio.channels.FileChannel;
import java.nio.channels.FileLock;
import java.nio.channels.OverlappingFileLockException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.nio.file.attribute.BasicFileAttributes;
import java.nio.file.attribute.FileTime;

/** Cleans Vaadin's generated Vite script only when the last workspace user releases it. */
final class FrontendWorkspace implements AutoCloseable {
    private final FileChannel channel;
    private final FileLock lease;
    private final Path script;
    private final boolean initiallyAbsent;
    private FileStamp generated;

    FrontendWorkspace(Path module) throws IOException {
        Path target = Files.createDirectories(module.resolve("target"));
        channel = FileChannel.open(target.resolve(".vatori-frontend.lock"),
                StandardOpenOption.CREATE, StandardOpenOption.READ, StandardOpenOption.WRITE);
        try {
            lease = channel.lock(0, Long.MAX_VALUE, true);
            script = module.resolve("vite.generated.ts");
            initiallyAbsent = Files.notExists(script, LinkOption.NOFOLLOW_LINKS);
        } catch (IOException | RuntimeException failure) {
            channel.close();
            throw failure;
        }
    }

    void prepared() throws IOException {
        if (initiallyAbsent) {
            generated = FileStamp.read(script);
        }
    }

    @Override
    public void close() throws IOException {
        if (!channel.isOpen()) {
            return;
        }
        try (channel) {
            lease.release();
            if (generated == null) {
                return;
            }
            // Another CLI can still be serving these files. Its lease covers
            // the full lifetime of Vite, including reload and shutdown.
            try (FileLock cleanup = channel.tryLock()) {
                if (cleanup != null && generated.equals(FileStamp.read(script))) {
                    Files.deleteIfExists(script);
                }
            } catch (OverlappingFileLockException busy) {
                // Another invocation in this JVM still owns the workspace.
            }
        }
    }

    private record FileStamp(Object identity, FileTime modified, String contents) {
        private static final int MAX_SCRIPT_BYTES = 1024 * 1024;

        static FileStamp read(Path path) throws IOException {
            try {
                BasicFileAttributes attributes = Files.readAttributes(
                        path, BasicFileAttributes.class, LinkOption.NOFOLLOW_LINKS);
                if (!attributes.isRegularFile() || attributes.fileKey() == null
                        || attributes.size() > MAX_SCRIPT_BYTES) {
                    return null;
                }
                try (var input = Files.newInputStream(path, LinkOption.NOFOLLOW_LINKS)) {
                    byte[] bytes = input.readNBytes(MAX_SCRIPT_BYTES + 1);
                    String contents = new String(bytes, StandardCharsets.UTF_8);
                    if (bytes.length != attributes.size() ||
                            !contents.startsWith("/**\n * NOTICE: this is an auto-generated file")) {
                        return null;
                    }
                    return new FileStamp(attributes.fileKey(), attributes.lastModifiedTime(), contents);
                }
            } catch (NoSuchFileException missing) {
                return null;
            }
        }
    }
}
