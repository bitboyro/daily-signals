package ro.bitboy.dailysignals.ci;

import org.junit.platform.engine.TestExecutionResult;
import org.junit.platform.engine.TestSource;
import org.junit.platform.engine.support.descriptor.ClassSource;
import org.junit.platform.engine.support.descriptor.MethodSource;
import org.junit.platform.launcher.TestExecutionListener;
import org.junit.platform.launcher.TestIdentifier;

import java.io.IOException;
import java.io.UncheckedIOException;
import java.lang.reflect.Method;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;

/**
 * Splits the JaCoCo execution data of one Surefire fork per test, so every runner selection gets
 * coverage for exactly the cases it requested even when several selections share a JVM.
 *
 * <p>Active only when the runner sets {@code DLAB_COVERAGE_DIR} and the JaCoCo agent from the
 * project's existing {@code prepare-agent} execution is attached; otherwise it does nothing.
 * Data recorded while a test method runs goes to {@code MODULE/CLASS#METHOD.exec}; data recorded
 * for a class outside its methods (class setup and teardown) goes to {@code MODULE/CLASS.exec};
 * anything else goes to {@code MODULE/_unattributed.exec}. Files are appended in JaCoCo's
 * exec format, which allows concatenated sessions.
 */
public final class CoverageListener implements TestExecutionListener {
    private final Path directory;
    private final Object agent;
    private final Method executionData;

    public CoverageListener() {
        Path configured = null;
        Object found = null;
        Method dump = null;
        String root = System.getenv("DLAB_COVERAGE_DIR");
        if (root != null && !root.isBlank()) {
            try {
                ClassLoader system = ClassLoader.getSystemClassLoader();
                Class<?> runtime = system.loadClass("org.jacoco.agent.rt.RT");
                found = runtime.getMethod("getAgent").invoke(null);
                dump = system.loadClass("org.jacoco.agent.rt.IAgent").getMethod("getExecutionData", boolean.class);
                String basedir = System.getProperty("basedir", System.getProperty("user.dir"));
                configured = Path.of(root).resolve(Path.of(basedir).getFileName().toString());
                Files.createDirectories(configured);
            } catch (ReflectiveOperationException | IOException | RuntimeException unavailable) {
                System.err.println("[dlab] per-test coverage disabled: " + unavailable);
                configured = null;
                found = null;
                dump = null;
            }
        }
        directory = configured;
        agent = found;
        executionData = dump;
    }

    @Override
    public void executionStarted(TestIdentifier identifier) {
        if (agent == null) {
            return;
        }
        TestSource source = identifier.getSource().orElse(null);
        if (identifier.isTest() && source instanceof MethodSource method) {
            flush(method.getClassName() + ".exec");
        } else if (source instanceof ClassSource) {
            flush("_unattributed.exec");
        }
    }

    @Override
    public void executionFinished(TestIdentifier identifier, TestExecutionResult result) {
        if (agent == null) {
            return;
        }
        TestSource source = identifier.getSource().orElse(null);
        if (identifier.isTest() && source instanceof MethodSource method) {
            flush(method.getClassName() + "#" + method.getMethodName() + ".exec");
        } else if (source instanceof ClassSource type) {
            flush(type.getClassName() + ".exec");
        }
    }

    @Override
    public void executionSkipped(TestIdentifier identifier, String reason) {
        if (agent != null && identifier.getSource().orElse(null) instanceof ClassSource type) {
            flush(type.getClassName() + ".exec");
        }
    }

    private void flush(String file) {
        try {
            byte[] data = (byte[]) executionData.invoke(agent, true);
            Files.write(directory.resolve(file), data, StandardOpenOption.CREATE, StandardOpenOption.APPEND);
        } catch (ReflectiveOperationException failure) {
            throw new IllegalStateException("cannot read JaCoCo execution data", failure);
        } catch (IOException failure) {
            throw new UncheckedIOException(failure);
        }
    }
}
