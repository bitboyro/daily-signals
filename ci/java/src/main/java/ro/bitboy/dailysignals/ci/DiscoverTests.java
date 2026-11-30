package ro.bitboy.dailysignals.ci;

import java.io.IOException;
import java.lang.annotation.Annotation;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.net.URL;
import java.net.URLClassLoader;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.TreeSet;
import java.util.stream.Stream;

/**
 * Lists the JUnit Jupiter test methods Surefire would run in each module, using the compiled
 * test classes and the module's resolved test classpath.
 *
 * <p>Arguments: {@code OUTPUT MODULE TEST_CLASSES CLASSPATH_FILE [MODULE TEST_CLASSES CLASSPATH_FILE ...]}.
 * A method is a test when one of its annotations is meta-annotated with JUnit's {@code @Testable},
 * which is how {@code @Test}, {@code @ParameterizedTest}, {@code @RepeatedTest}, {@code @TestFactory}
 * and {@code @TestTemplate} mark themselves. Classes follow Surefire's default includes.
 * Output is deterministic JSON (sorted) so the inventory digest depends only on the revision.
 */
public final class DiscoverTests {
    private static final String TESTABLE = "org.junit.platform.commons.annotation.Testable";

    private DiscoverTests() {
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 4 || (args.length - 1) % 3 != 0) {
            throw new IllegalArgumentException("usage: OUTPUT (MODULE TEST_CLASSES CLASSPATH_FILE)+");
        }
        StringBuilder json = new StringBuilder("{\"modules\":{");
        for (int i = 1; i < args.length; i += 3) {
            if (i > 1) {
                json.append(',');
            }
            json.append(quote(args[i])).append(':')
                    .append(discover(Path.of(args[i + 1]), Path.of(args[i + 2])));
        }
        json.append("}}\n");
        Files.writeString(Path.of(args[0]), json, StandardCharsets.UTF_8);
    }

    private static String discover(Path testClasses, Path classpathFile) throws Exception {
        List<URL> urls = new ArrayList<>();
        urls.add(testClasses.toUri().toURL());
        String classpath = Files.readString(classpathFile, StandardCharsets.UTF_8).trim();
        for (String entry : classpath.isEmpty() ? new String[0] : classpath.split(java.io.File.pathSeparator)) {
            urls.add(Path.of(entry).toUri().toURL());
        }
        Map<String, String> classes = new TreeMap<>();
        List<String> problems = new ArrayList<>();
        try (URLClassLoader loader = new URLClassLoader(urls.toArray(URL[]::new), ClassLoader.getPlatformClassLoader())) {
            Class<? extends Annotation> testable = loader.loadClass(TESTABLE).asSubclass(Annotation.class);
            for (String name : classNames(testClasses)) {
                Class<?> type;
                try {
                    type = Class.forName(name, false, loader);
                } catch (LinkageError | ClassNotFoundException error) {
                    problems.add(name + ": " + error);
                    continue;
                }
                if (name.contains("$")) {
                    if (!testMethods(type, testable).isEmpty() || hasAnnotation(type, "org.junit.jupiter.api.Nested")) {
                        problems.add(name + ": nested test classes are not supported by the repository runner");
                    }
                    continue;
                }
                if (!surefireIncludes(name) || type.isInterface() || Modifier.isAbstract(type.getModifiers())) {
                    continue;
                }
                TreeMap<String, TreeSet<String>> methods = testMethods(type, testable);
                if (!methods.isEmpty()) {
                    classes.put(name, describe(type, methods));
                }
            }
        }
        StringBuilder out = new StringBuilder("{\"classes\":{");
        boolean first = true;
        for (var entry : classes.entrySet()) {
            out.append(first ? "" : ",").append(quote(entry.getKey())).append(':').append(entry.getValue());
            first = false;
        }
        out.append("},\"problems\":[");
        for (int i = 0; i < problems.size(); i++) {
            out.append(i == 0 ? "" : ",").append(quote(problems.get(i)));
        }
        return out.append("]}").toString();
    }

    private static List<String> classNames(Path root) throws IOException {
        if (!Files.isDirectory(root)) {
            return List.of();
        }
        try (Stream<Path> files = Files.walk(root)) {
            return files.filter(path -> path.toString().endsWith(".class"))
                    .map(path -> root.relativize(path).toString())
                    .map(path -> path.substring(0, path.length() - ".class".length()).replace(java.io.File.separatorChar, '.'))
                    .filter(name -> !name.endsWith("module-info") && !name.endsWith("package-info"))
                    .sorted()
                    .toList();
        }
    }

    /** Surefire's default includes: Test*, *Test, *Tests and *TestCase. */
    private static boolean surefireIncludes(String binaryName) {
        String simple = binaryName.substring(binaryName.lastIndexOf('.') + 1);
        return simple.startsWith("Test") || simple.endsWith("Test") || simple.endsWith("Tests") || simple.endsWith("TestCase");
    }

    private static TreeMap<String, TreeSet<String>> testMethods(Class<?> type, Class<? extends Annotation> testable) {
        TreeMap<String, TreeSet<String>> names = new TreeMap<>();
        List<Class<?>> hierarchy = new ArrayList<>();
        for (Class<?> current = type; current != null && current != Object.class; current = current.getSuperclass()) {
            hierarchy.add(current);
            hierarchy.addAll(List.of(current.getInterfaces()));
        }
        for (Class<?> owner : hierarchy) {
            for (Method method : owner.getDeclaredMethods()) {
                int modifiers = method.getModifiers();
                if (method.isSynthetic() || Modifier.isPrivate(modifiers) || Modifier.isStatic(modifiers)) {
                    continue;
                }
                if (owner.isInterface() && !method.isDefault()) {
                    continue;
                }
                boolean test = false;
                for (Annotation annotation : method.getAnnotations()) {
                    test |= annotation.annotationType().isAnnotationPresent(testable);
                }
                if (test) {
                    names.computeIfAbsent(method.getName(), name -> new TreeSet<>()).addAll(conditions(method.getAnnotations()));
                }
            }
        }
        return names;
    }

    private static boolean hasAnnotation(Class<?> type, String annotationName) {
        for (Annotation annotation : type.getAnnotations()) {
            if (annotation.annotationType().getName().equals(annotationName)) {
                return true;
            }
        }
        return false;
    }

    /** Records class-level conditions so the runner can tell which environment a class needs. */
    private static String describe(Class<?> type, TreeMap<String, TreeSet<String>> methods) {
        StringBuilder out = new StringBuilder("{\"conditions\":").append(array(conditions(type.getAnnotations())));
        out.append(",\"methods\":{");
        int i = 0;
        for (var method : methods.entrySet()) {
            out.append(i++ == 0 ? "" : ",").append(quote(method.getKey())).append(':').append(array(method.getValue()));
        }
        return out.append("}}").toString();
    }

    /** JUnit conditions such as {@code @Disabled} or {@code @EnabledIfEnvironmentVariable(named = "X")}. */
    private static TreeSet<String> conditions(Annotation[] annotations) {
        TreeSet<String> conditions = new TreeSet<>();
        for (Annotation annotation : annotations) {
            String kind = annotation.annotationType().getName();
            if (kind.startsWith("org.junit.jupiter.api.condition.") || kind.equals("org.junit.jupiter.api.Disabled")) {
                conditions.add(kind.substring(kind.lastIndexOf('.') + 1) + named(annotation));
            }
        }
        return conditions;
    }

    private static String array(TreeSet<String> values) {
        StringBuilder out = new StringBuilder("[");
        int i = 0;
        for (String value : values) {
            out.append(i++ == 0 ? "" : ",").append(quote(value));
        }
        return out.append(']').toString();
    }

    private static String named(Annotation annotation) {
        try {
            Object value = annotation.annotationType().getMethod("named").invoke(annotation);
            return ":" + value;
        } catch (ReflectiveOperationException absent) {
            return "";
        }
    }

    static String quote(String value) {
        StringBuilder out = new StringBuilder("\"");
        for (char c : value.toCharArray()) {
            switch (c) {
                case '"' -> out.append("\\\"");
                case '\\' -> out.append("\\\\");
                case '\n' -> out.append("\\n");
                case '\r' -> out.append("\\r");
                case '\t' -> out.append("\\t");
                default -> {
                    if (c < 0x20) {
                        out.append(String.format("\\u%04x", (int) c));
                    } else {
                        out.append(c);
                    }
                }
            }
        }
        return out.append('"').toString();
    }
}
