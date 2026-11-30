package ro.bitboy.dailysignals.ci;

import org.jacoco.core.analysis.Analyzer;
import org.jacoco.core.analysis.CoverageBuilder;
import org.jacoco.core.analysis.IBundleCoverage;
import org.jacoco.core.analysis.IPackageCoverage;
import org.jacoco.core.analysis.ISourceFileCoverage;
import org.jacoco.core.tools.ExecFileLoader;
import org.jacoco.report.DirectorySourceFileLocator;
import org.jacoco.report.IReportGroupVisitor;
import org.jacoco.report.IReportVisitor;
import org.jacoco.report.xml.XMLFormatter;

import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.TreeSet;

/**
 * Writes one JaCoCo XML report per runner selection from the per-test execution data that
 * {@link CoverageListener} recorded, in a single JVM.
 *
 * <p>The argument is a tab-separated manifest. {@code M NAME CLASSES SOURCES REPO_PREFIX} declares a
 * module's main classes; {@code S OUTPUT_DIR} starts a selection; {@code E EXEC_FILE} adds execution
 * data to the current selection. For each selection the tool writes {@code jacoco.xml},
 * {@code jacoco.exec} (the merged data) and {@code covered-paths.txt} (repository-relative source
 * files with at least one covered line).
 */
public final class CoverageReport {
    private record Module(String name, Path classes, Path sources, String repoPrefix) {
    }

    private CoverageReport() {
    }

    public static void main(String[] args) throws IOException {
        if (args.length != 1) {
            throw new IllegalArgumentException("usage: MANIFEST");
        }
        List<Module> modules = new ArrayList<>();
        Path output = null;
        List<Path> exec = new ArrayList<>();
        for (String line : Files.readAllLines(Path.of(args[0]), StandardCharsets.UTF_8)) {
            if (line.isBlank()) {
                continue;
            }
            String[] field = line.split("\t");
            switch (field[0]) {
                case "M" -> modules.add(new Module(field[1], Path.of(field[2]), Path.of(field[3]), field[4]));
                case "S" -> {
                    if (output != null) {
                        report(output, exec, modules);
                    }
                    output = Path.of(field[1]);
                    exec = new ArrayList<>();
                }
                case "E" -> exec.add(Path.of(field[1]));
                default -> throw new IllegalArgumentException("unknown manifest line: " + line);
            }
        }
        if (output != null) {
            report(output, exec, modules);
        }
    }

    private static void report(Path output, List<Path> exec, List<Module> modules) throws IOException {
        Files.createDirectories(output);
        ExecFileLoader loader = new ExecFileLoader();
        for (Path file : exec) {
            if (Files.isRegularFile(file)) {
                loader.load(file.toFile());
            }
        }
        loader.save(output.resolve("jacoco.exec").toFile(), false);
        TreeSet<String> covered = new TreeSet<>();
        try (OutputStream xml = Files.newOutputStream(output.resolve("jacoco.xml"))) {
            IReportVisitor visitor = new XMLFormatter().createVisitor(xml);
            visitor.visitInfo(loader.getSessionInfoStore().getInfos(), loader.getExecutionDataStore().getContents());
            IReportGroupVisitor group = visitor.visitGroup("daily-signals");
            for (Module module : modules) {
                CoverageBuilder builder = new CoverageBuilder();
                if (Files.isDirectory(module.classes())) {
                    new Analyzer(loader.getExecutionDataStore(), builder).analyzeAll(module.classes().toFile());
                }
                IBundleCoverage bundle = builder.getBundle(module.name());
                group.visitBundle(bundle, new DirectorySourceFileLocator(module.sources().toFile(), "UTF-8", 4));
                for (IPackageCoverage pkg : bundle.getPackages()) {
                    for (ISourceFileCoverage source : pkg.getSourceFiles()) {
                        if (source.getLineCounter().getCoveredCount() > 0) {
                            String directory = pkg.getName().isEmpty() ? "" : pkg.getName() + "/";
                            covered.add(module.repoPrefix() + directory + source.getName());
                        }
                    }
                }
            }
            visitor.visitEnd();
        }
        Files.write(output.resolve("covered-paths.txt"), covered, StandardCharsets.UTF_8);
    }
}
