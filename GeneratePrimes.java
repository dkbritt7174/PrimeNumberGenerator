import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.lang.invoke.MethodHandles;
import java.lang.invoke.VarHandle;
import java.lang.management.ManagementFactory;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.Locale;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.zip.CRC32;

/**
 * Generates the first N primes and writes them to a pipe-delimited file.
 *
 * <p>Requires Java 17 or newer. Run it directly:
 *
 * <pre>java GeneratePrimes.java [count] [--segments 1M] [--output primes.txt]
 *                          [--output-buffer 4M]</pre>
 *
 * <p>If the output name ends in {@code .gz}, the same text is written as a
 * gzip file, about 6 times smaller for 1 billion primes, so much less has to reach the disk.
 *
 * <p>The sieve stores one bit per odd number, works in blocks that fit the CPU's
 * L1 cache, and runs on one thread per available core. The main thread writes
 * the finished segments in order.
 */
public class GeneratePrimes {
    private static final int PHASES = 4;

    public static void main(String[] args) {
        Config config;
        try {
            config = Config.parse(args);
        } catch (IllegalArgumentException error) {
            System.err.println("error: " + error.getMessage());
            System.err.println(Config.USAGE);
            System.exit(2);
            return;
        }
        if (config == null) {
            System.out.println(Config.USAGE);
            return;
        }
        try {
            new Generator(config).run();
        } catch (IOException error) {
            System.err.println("error: could not write output: " + error.getMessage());
            System.exit(1);
        } catch (ExecutionException | InterruptedException error) {
            System.err.println("error: sieving failed: " + error);
            System.exit(1);
        }
    }

    static String formatDuration(long nanos) {
        long hundredths = Math.round(nanos / 1e7);
        return String.format(Locale.ROOT, "%02d:%02d:%05.2f",
                hundredths / 360_000, hundredths / 6_000 % 60, hundredths % 6_000 / 100.0);
    }

    /** Validated command-line settings. */
    static final class Config {
        static final String USAGE = String.join("\n",
                "usage: java GeneratePrimes.java [count] [--segments SIZE] [--output FILE]",
                "                               [--output-buffer SIZE]",
                "  count            how many primes to generate (default: 1000000000)",
                "  --segments       numbers per segment, K/M/G suffix allowed (default: 1M)",
                "  --output         output file (default: primes.txt); end it in .gz",
                "                   to save a much smaller compressed file, faster",
                "  --output-buffer  write buffer size, K/M/G suffix allowed (default: 4M)");

        long limit = 1_000_000_000L;
        int segmentSize = 1 << 20;
        String outPath = "primes.txt";
        long bufferSize = 4 << 20;

        boolean compress() {
            return outPath.toLowerCase(Locale.ROOT).endsWith(".gz");
        }

        /** Returns null when help was requested. */
        static Config parse(String[] args) {
            Config config = new Config();
            boolean sawCount = false;
            for (int i = 0; i < args.length; i++) {
                String name = args[i];
                String value = null;
                if (name.equals("-h") || name.equals("--help")) {
                    return null;
                }
                if (!name.startsWith("--")) {
                    if (sawCount) {
                        throw new IllegalArgumentException("unexpected argument: " + name);
                    }
                    sawCount = true;
                    config.limit = parseCount(name);
                    continue;
                }
                int equals = name.indexOf('=');
                if (equals >= 0) {
                    value = name.substring(equals + 1);
                    name = name.substring(0, equals);
                } else if (i + 1 < args.length) {
                    value = args[++i];
                }
                if (value == null || value.isEmpty()) {
                    throw new IllegalArgumentException(name + " needs a value");
                }
                switch (name) {
                    case "--segments" -> {
                        long size = parseSize(value);
                        if (size > 1 << 30) {
                            throw new IllegalArgumentException("--segments cannot exceed 1G");
                        }
                        config.segmentSize = (int) size;
                    }
                    case "--output" -> config.outPath = value;
                    case "--output-buffer" -> config.bufferSize = parseSize(value);
                    default -> throw new IllegalArgumentException("unknown option: " + name);
                }
            }
            return config;
        }

        private static long parseCount(String text) {
            try {
                long count = Long.parseLong(text.replace("_", ""));
                if (count >= 1 && count <= 100_000_000_000L) {
                    return count;
                }
            } catch (NumberFormatException ignored) {
                // Reported below.
            }
            throw new IllegalArgumentException("count must be from 1 to 100000000000");
        }

        private static long parseSize(String text) {
            String cleaned = text.trim().toUpperCase(Locale.ROOT);
            int shift = 0;
            if (!cleaned.isEmpty()) {
                int suffix = "KMG".indexOf(cleaned.charAt(cleaned.length() - 1));
                if (suffix >= 0) {
                    shift = 10 * (suffix + 1);
                    cleaned = cleaned.substring(0, cleaned.length() - 1);
                }
            }
            try {
                long size = Long.parseLong(cleaned);
                if (size >= 1 && size <= Long.MAX_VALUE >> shift) {
                    return size << shift;
                }
            } catch (NumberFormatException ignored) {
                // Reported below.
            }
            throw new IllegalArgumentException("invalid size: " + text);
        }
    }

    /** Progress bar for one phase, with percentage, elapsed time and ETA. */
    static final class PhaseProgress {
        private static final boolean INTERACTIVE = isTerminal();

        private final String label;
        private final long total;
        private final long start = System.nanoTime();
        private long done;
        private long lastDraw;
        private long lastStep = -1;

        PhaseProgress(int number, String name, long total) {
            this.label = String.format("[%d/%d] %-24s", number, PHASES, name);
            this.total = Math.max(1, total);
            draw(true);
        }

        private static boolean isTerminal() {
            Object console = System.console();
            if (console == null) {
                return false;
            }
            try {
                // Java 22+ returns a console even when output is redirected.
                return (Boolean) console.getClass().getMethod("isTerminal").invoke(console);
            } catch (ReflectiveOperationException older) {
                return true;
            }
        }

        void update(long amount) {
            done = Math.min(total, done + amount);
            draw(false);
        }

        /** Ends the phase and returns how long it took, in nanoseconds. */
        long finish() {
            long elapsed = System.nanoTime() - start;
            draw(true);
            if (INTERACTIVE) {
                System.err.println();
            }
            return elapsed;
        }

        private void draw(boolean force) {
            long now = System.nanoTime();
            long step = done * 10 / total;
            if (INTERACTIVE) {
                if (!force && now - lastDraw < 200_000_000L) {
                    return;
                }
            } else if (step == lastStep) {
                return;
            }
            lastDraw = now;
            lastStep = step;

            int filled = (int) (done * 20 / total);
            long elapsed = now - start;
            String line = String.format(Locale.US, "%s |%s%s| %3d%% %,d/%,d elapsed %s",
                    label, "#".repeat(filled), "-".repeat(20 - filled), done * 100 / total,
                    done, total, formatDuration(elapsed));
            if (done > 0 && done < total) {
                line += " ETA " + formatDuration((long) (elapsed * (double) (total - done) / done));
            }
            if (INTERACTIVE) {
                System.err.print("\r" + line + "\033[K");
                System.err.flush();
            } else {
                System.err.println(line);
            }
        }
    }

    /** One finished segment: its encoded primes and a reusable buffer. */
    static final class Chunk {
        final byte[] data;
        final byte[] packed; // gzip copy of data, or null for plain text output
        int length;
        int packedLength;
        int count;

        Chunk(int capacity, boolean compress) {
            data = new byte[capacity];
            packed = compress ? new byte[capacity + 1024] : null;
        }
    }

    /**
     * Gzip compressor made for lists of increasing primes. Neighbouring entries
     * share their leading digits, so each one is stored as "copy that many
     * characters from the previous entry" plus the few digits that differ, using
     * a fixed Huffman code tuned for this data. Each call writes one complete gzip
     * member; members placed end to end are still a valid gzip file.
     */
    static final class Gzip {
        private static final VarHandle LONGS =
                MethodHandles.byteArrayViewVarHandle(long[].class, ByteOrder.LITTLE_ENDIAN);
        private static final VarHandle INTS =
                MethodHandles.byteArrayViewVarHandle(int[].class, ByteOrder.LITTLE_ENDIAN);
        private static final int END_OF_BLOCK = 256;
        private static final int[] LITERAL_BITS = literalLengths();
        private static final int[] LITERAL_CODES = codes(LITERAL_BITS);
        private static final int[] DISTANCE_BITS = {3, 4, 4, 4, 4, 4, 1, 4};
        private static final int[] DISTANCE_CODES = codes(DISTANCE_BITS);
        private static final int[] DISTANCE_BASE = {1, 2, 3, 4, 5, 7, 9, 13};
        private static final int[] DISTANCE_EXTRA = {0, 0, 0, 0, 1, 1, 2, 2};
        private static final int[] LENGTH_BASE = {3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17};
        private static final int[] LENGTH_EXTRA = {0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1};

        private final byte[] out;
        private int position;
        private long pending;
        private int pendingBits;

        private Gzip(byte[] out) {
            this.out = out;
        }

        /** Code lengths for literals and copy lengths, measured from real prime lists. */
        private static int[] literalLengths() {
            int[] bits = new int[269];
            int[] digits = {5, 3, 5, 3, 5, 5, 5, 3, 5, 3};
            System.arraycopy(digits, 0, bits, '0', digits.length);
            bits['|'] = 10;
            int[] tail = {10, 10, 10, 10, 7, 6, 4, 4, 3, 5, 10, 10, 10}; // symbols 256..268
            System.arraycopy(tail, 0, bits, END_OF_BLOCK, tail.length);
            return bits;
        }

        /** Canonical Huffman codes, bit-reversed as DEFLATE stores them. */
        private static int[] codes(int[] lengths) {
            int[] codes = new int[lengths.length];
            int code = 0;
            for (int bits = 1; bits <= 15; bits++) {
                for (int symbol = 0; symbol < lengths.length; symbol++) {
                    if (lengths[symbol] == bits) {
                        codes[symbol] = Integer.reverse(code++) >>> (32 - bits);
                    }
                }
                code <<= 1;
            }
            return codes;
        }

        /**
         * Compresses {@code length} bytes of "prime|" entries into {@code out} and
         * returns the compressed size. {@code text} needs 16 spare bytes at the end.
         */
        static int compress(byte[] text, int length, byte[] out) {
            Gzip gzip = new Gzip(out);
            INTS.set(out, 0, 0x00088b1f);   // gzip magic number, deflate, no flags
            INTS.set(out, 4, 0);            // no timestamp
            out[8] = 0;
            out[9] = (byte) 255;            // unknown operating system
            gzip.position = 10;
            gzip.writeBlockHeader();
            gzip.writeEntries(text, length);
            CRC32 crc = new CRC32();
            crc.update(text, 0, length);
            INTS.set(out, gzip.position, (int) crc.getValue());
            INTS.set(out, gzip.position + 4, length);
            return gzip.position + 8;
        }

        private void put(int value, int bits) {
            pending |= (long) value << pendingBits;
            pendingBits += bits;
            LONGS.set(out, position, pending);
            position += pendingBits >>> 3;
            pending >>>= pendingBits & 56;
            pendingBits &= 7;
        }

        private void symbol(int symbol) {
            put(LITERAL_CODES[symbol], LITERAL_BITS[symbol]);
        }

        /** Describes the two Huffman codes, as a DEFLATE "dynamic" block requires. */
        private void writeBlockHeader() {
            put(1, 1);                          // last block of this member
            put(2, 2);                          // dynamic Huffman codes
            put(LITERAL_BITS.length - 257, 5);
            put(DISTANCE_BITS.length - 1, 5);
            put(19 - 4, 4);
            // The code lengths themselves are sent as plain 4-bit values: symbols
            // 16, 17 and 18 (listed first) are unused, and 0..15 get 4 bits each.
            for (int i = 0; i < 19; i++) {
                put(i < 3 ? 0 : 4, 3);
            }
            for (int bits : LITERAL_BITS) {
                put(Integer.reverse(bits) >>> 28, 4);
            }
            for (int bits : DISTANCE_BITS) {
                put(Integer.reverse(bits) >>> 28, 4);
            }
        }

        private void writeEntries(byte[] text, int length) {
            int size = 2;       // characters in the current entry, including '|'
            int previous = 0;   // size of the entry before it
            for (int at = 0; at < length; at += size) {
                while (text[at + size - 1] != '|') {
                    size++;     // primes only get longer
                }
                int digit = 0;
                // Copying needs a '|' before the earlier entry, so not the second one.
                if (size == previous && at > size) {
                    int shared = Math.min(sharedPrefix(text, at, size), size - 1);
                    if (shared >= 2) {
                        copy(shared + 1, size);     // the previous '|' and the prefix
                        digit = shared;
                    } else {
                        symbol('|');
                    }
                } else if (at > 0) {
                    symbol('|');
                }
                for (; digit < size - 1; digit++) {
                    symbol(text[at + digit]);
                }
                previous = size;
            }
            if (length > 0) {
                symbol('|');
            }
            symbol(END_OF_BLOCK);
            LONGS.set(out, position, pending);
            position += (pendingBits + 7) >>> 3;
        }

        /** Leading characters (up to 16) shared with the entry {@code back} bytes earlier. */
        private static int sharedPrefix(byte[] text, int at, int back) {
            long difference = (long) LONGS.get(text, at) ^ (long) LONGS.get(text, at - back);
            if (difference != 0) {
                return Long.numberOfTrailingZeros(difference) >>> 3;
            }
            difference = (long) LONGS.get(text, at + 8) ^ (long) LONGS.get(text, at + 8 - back);
            return 8 + (Long.numberOfTrailingZeros(difference) >>> 3);
        }

        /** Writes "repeat {@code length} bytes from {@code distance} bytes back". */
        private void copy(int length, int distance) {
            int i = LENGTH_BASE.length - 1;
            while (LENGTH_BASE[i] > length) {
                i--;
            }
            symbol(257 + i);
            put(length - LENGTH_BASE[i], LENGTH_EXTRA[i]);
            int d = DISTANCE_BASE.length - 1;
            while (DISTANCE_BASE[d] > distance) {
                d--;
            }
            put(DISTANCE_CODES[d], DISTANCE_BITS[d]);
            put(distance - DISTANCE_BASE[d], DISTANCE_EXTRA[d]);
        }
    }

    /**
     * Segmented sieve over odd numbers. Index k stands for the number 2k + 1, and
     * a set bit means composite. Instances are used by one thread at a time.
     */
    static final class SegmentSieve {
        private static final int BLOCK_WORDS = 4096;            // 32 KiB: fits L1
        private static final int BLOCK_BITS = BLOCK_WORDS * 64; // odd numbers per block
        // Primes 3..37 are marked a whole 64-bit word at a time from these patterns.
        private static final int[][] PATTERN_PRIMES =
                {{3, 5, 7, 11, 13}, {17, 19, 23}, {29, 31, 37}};
        static final int MAX_PATTERN_PRIME = 37;
        static final int[] SMALL_PRIMES = {2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37};
        private static final long[][] PATTERNS = buildPatterns();
        private static final long[] ENDINGS = buildEndings();
        private static final VarHandle LONGS =
                MethodHandles.byteArrayViewVarHandle(long[].class, ByteOrder.LITTLE_ENDIAN);

        private final int[] primes;
        private final int[] next;
        private final long[] bits = new long[BLOCK_WORDS];
        private final byte[] head = new byte[24];
        private long headStart = -1;
        private long headLow;
        private long headHigh;
        private int headLength;

        SegmentSieve(int[] largePrimes) {
            primes = largePrimes;
            next = new int[largePrimes.length];
        }

        /** Bit patterns of the small primes' multiples; each repeats every {@code period} words. */
        private static long[][] buildPatterns() {
            long[][] patterns = new long[PATTERN_PRIMES.length][];
            for (int i = 0; i < patterns.length; i++) {
                int period = 1;
                for (int p : PATTERN_PRIMES[i]) {
                    period *= p;
                }
                patterns[i] = new long[period + BLOCK_WORDS];
                for (int p : PATTERN_PRIMES[i]) {
                    for (long bit = p / 2; bit < 64L * patterns[i].length; bit += p) {
                        patterns[i][(int) (bit >>> 6)] |= 1L << bit;
                    }
                }
            }
            return patterns;
        }

        /** "dddd|" for every 4-digit ending, packed into the low bytes of a long. */
        private static long[] buildEndings() {
            long[] endings = new long[10_000];
            for (int i = 0; i < endings.length; i++) {
                long packed = (long) '|' << 32;
                for (int digit = 3, rest = i; digit >= 0; digit--, rest /= 10) {
                    packed |= (long) ('0' + rest % 10) << (8 * digit);
                }
                endings[i] = packed;
            }
            return endings;
        }

        /** Fills the chunk with "prime|" for every prime in [low, high). */
        void sieve(long low, long high, Chunk chunk) {
            byte[] out = chunk.data;
            int position = 0;
            int count = 0;
            for (int p : SMALL_PRIMES) {
                if (p >= low && p < high) {
                    position = appendSlow(out, position, p);
                    count++;
                }
            }

            long first = low >>> 1;
            long end = high >>> 1;
            long start = first & ~63L; // blocks start on a 64-bit word boundary
            int used = 0;
            for (; used < primes.length; used++) {
                long p = primes[used];
                long square = p * p;
                if (square >= high) {
                    break;
                }
                next[used] = square >= 2 * start + 1
                        ? (int) ((square >>> 1) - start)
                        : (int) (((p >>> 1) + p - start % p) % p);
            }

            for (long base = start; base < end; base += BLOCK_BITS) {
                int size = (int) Math.min(BLOCK_BITS, end - base);
                int words = (size + 63) >>> 6;
                markBlock(base, size, words, used);
                if (base == 0) {
                    bits[0] |= 0x7FFFFL; // k 0..18 is 1..37: not prime, or written above
                }
                if (base < first) {
                    bits[0] |= (1L << (first - base)) - 1;
                }
                if ((size & 63) != 0) {
                    bits[words - 1] |= -1L << size;
                }
                position = format(base, words, out, position);
                for (int w = 0; w < words; w++) {
                    count += 64 - Long.bitCount(bits[w]);
                }
            }
            chunk.length = position;
            chunk.count = count;
        }

        /** Marks the composites of one block. */
        private void markBlock(long base, int size, int words, int used) {
            long word = base >>> 6;
            long[] a = PATTERNS[0];
            long[] b = PATTERNS[1];
            long[] c = PATTERNS[2];
            int atA = (int) (word % (a.length - BLOCK_WORDS));
            int atB = (int) (word % (b.length - BLOCK_WORDS));
            int atC = (int) (word % (c.length - BLOCK_WORDS));
            for (int w = 0; w < words; w++) {
                bits[w] = a[atA + w] | b[atB + w] | c[atC + w];
            }
            for (int i = 0; i < used; i++) {
                next[i] = markPrime(bits, next[i], primes[i], size) - BLOCK_BITS;
            }
        }

        private static int markPrime(long[] bits, int k, int p, int size) {
            for (; k < size; k += p) {
                bits[k >>> 6] |= 1L << k;
            }
            return k;
        }

        /** Appends "prime|" for every unmarked bit and returns the new end position. */
        private int format(long base, int words, byte[] out, int position) {
            for (int w = 0; w < words; w++) {
                long survivors = ~bits[w];
                long wordStart = 2 * (base + 64L * w) + 1;
                while (survivors != 0) {
                    long n = wordStart + 2 * Long.numberOfTrailingZeros(survivors);
                    survivors &= survivors - 1;
                    if (n < 10_000) {
                        position = appendSlow(out, position, n);
                        continue;
                    }
                    // Neighbouring primes share every digit but the last four.
                    if (headStart < 0 || n - headStart >= 10_000 || n < headStart) {
                        setHead(n);
                    }
                    LONGS.set(out, position, headLow);
                    LONGS.set(out, position + 8, headHigh);
                    position += headLength;
                    LONGS.set(out, position, ENDINGS[(int) (n - headStart)]);
                    position += 5;
                }
            }
            return position;
        }

        private void setHead(long n) {
            headStart = n - n % 10_000;
            byte[] text = Long.toString(n / 10_000).getBytes(StandardCharsets.US_ASCII);
            Arrays.fill(head, (byte) 0);
            System.arraycopy(text, 0, head, 0, text.length);
            headLength = text.length;
            headLow = (long) LONGS.get(head, 0);
            headHigh = (long) LONGS.get(head, 8);
        }

        private static int appendSlow(byte[] out, int position, long n) {
            byte[] text = (n + "|").getBytes(StandardCharsets.US_ASCII);
            System.arraycopy(text, 0, out, position, text.length);
            return position + text.length;
        }
    }

    /** Writes chunks in order and stops at exactly the requested number of primes. */
    static final class PrimeWriter implements AutoCloseable {
        private static final int DIRECT_WRITE_SIZE = 64 * 1024;

        private final OutputStream file;
        private final byte[] buffer;
        private final long limit;
        private final boolean compress;
        private int buffered;
        long written;

        PrimeWriter(Config config) throws IOException {
            Path parent = Path.of(config.outPath).getParent();
            if (parent != null) {
                Files.createDirectories(parent);
            }
            file = new FileOutputStream(config.outPath);
            // Larger chunks skip the buffer, so it never needs to exceed this much.
            buffer = new byte[(int) Math.min(config.bufferSize, 16 << 20)];
            limit = config.limit;
            compress = config.compress();
        }

        /** Returns true once the requested number of primes has been written. */
        boolean write(Chunk chunk) throws IOException {
            long remaining = limit - written;
            int length = chunk.length;
            if (chunk.count >= remaining) {
                length = 0;
                for (long found = 0; found < remaining; length++) {
                    if (chunk.data[length] == '|') {
                        found++;
                    }
                }
                written = limit;
            } else {
                written += chunk.count;
            }
            if (!compress) {
                store(chunk.data, length);
            } else if (length == chunk.length) {
                store(chunk.packed, chunk.packedLength);
            } else { // the last chunk was cut short, so compress what is left
                store(chunk.packed, Gzip.compress(chunk.data, length, chunk.packed));
            }
            return written >= limit;
        }

        private void store(byte[] data, int length) throws IOException {
            if (length < Math.min(DIRECT_WRITE_SIZE, buffer.length)) {
                if (buffered + length > buffer.length) {
                    flush();
                }
                System.arraycopy(data, 0, buffer, buffered, length);
                buffered += length;
            } else {
                flush();
                file.write(data, 0, length);
            }
        }

        private void flush() throws IOException {
            file.write(buffer, 0, buffered);
            buffered = 0;
        }

        @Override
        public void close() throws IOException {
            try (file) {
                flush();
            }
        }
    }

    /** Runs the four phases and reports their times. */
    static final class Generator {
        private final Config config;
        private final int threads = Runtime.getRuntime().availableProcessors();

        Generator(Config config) {
            this.config = config;
        }

        static long upperBound(long n) {
            if (n < 6) {
                return new long[] {3, 4, 6, 8, 12}[(int) n - 1];
            }
            double logN = Math.log(n);
            double logLogN = Math.log(logN);
            if (n >= 688_383) {
                double bound = n * (logN + logLogN - 1.0 + (logLogN - 2.0) / logN);
                return (long) (bound * 1.002) + 100;
            }
            return (long) (n * (logN + logLogN)) + 2;
        }

        void run() throws IOException, ExecutionException, InterruptedException {
            long runStart = System.nanoTime();

            PhaseProgress progress = new PhaseProgress(1, "Preparing", 1);
            long upper = upperBound(config.limit);
            int root = (int) Math.sqrt((double) upper) + 1;
            progress.update(1);
            long preparing = progress.finish();
            var system = (com.sun.management.OperatingSystemMXBean)
                    ManagementFactory.getOperatingSystemMXBean();
            System.out.printf("Detected %d CPU core(s), %d GiB RAM.%n",
                    threads, system.getTotalMemorySize() >> 30);
            System.out.printf(Locale.US, "Upper bound for the %,d-th prime: %,d%n",
                    config.limit, upper);

            progress = new PhaseProgress(2, "Finding base primes", root);
            int[] largePrimes = basePrimes(root);
            progress.update(root);
            long finding = progress.finish();
            int smallCount = 0;
            for (int p : SegmentSieve.SMALL_PRIMES) {
                smallCount += p <= root ? 1 : 0;
            }
            System.out.printf(Locale.US, "Base primes up to %,d: %,d%n",
                    root, largePrimes.length + smallCount);

            long segments = upper / config.segmentSize + 1;
            progress = new PhaseProgress(3, "Planning segments", segments);
            progress.update(segments);
            long planning = progress.finish();
            int workers = (int) Math.min(threads, segments);
            System.out.printf(Locale.US,
                    "%,d segment(s) of %,d numbers, %d worker thread(s).%n",
                    segments, config.segmentSize, workers);

            long written;
            long sieving;
            try (PrimeWriter writer = new PrimeWriter(config)) {
                progress = new PhaseProgress(4, "Sieving and writing", config.limit);
                sieveAndWrite(largePrimes, upper, segments, workers, writer, progress);
                written = writer.written;
            }
            sieving = progress.finish();

            System.out.printf(Locale.US, "Finished - %,d prime(s) written to '%s'.%n",
                    written, config.outPath);
            String oneLineEach = config.compress()
                    ? "zcat " + config.outPath + " | tr '|' '\\n'"
                    : "tr '|' '\\n' < " + config.outPath;
            System.out.println("Each prime is followed by a pipe character '|'. "
                    + "You can `" + oneLineEach + "` to get one prime per line.");
            System.out.println("Phase times: preparing " + formatDuration(preparing)
                    + ", base primes " + formatDuration(finding)
                    + ", planning " + formatDuration(planning)
                    + ", sieving and writing " + formatDuration(sieving));
            System.out.println("Total time elapsed: "
                    + formatDuration(System.nanoTime() - runStart));
        }

        /** Primes above 37 and up to limit; smaller ones are handled by the patterns. */
        private static int[] basePrimes(int limit) {
            boolean[] composite = new boolean[limit + 1];
            int[] found = new int[limit / 2 + 1];
            int size = 0;
            for (int n = 3; n <= limit; n += 2) {
                if (composite[n]) {
                    continue;
                }
                if (n > SegmentSieve.MAX_PATTERN_PRIME) {
                    found[size++] = n;
                }
                for (long m = (long) n * n; m <= limit; m += 2L * n) {
                    composite[(int) m] = true;
                }
            }
            return Arrays.copyOf(found, size);
        }

        private void sieveAndWrite(int[] largePrimes, long upper, long segments, int workers,
                PrimeWriter writer, PhaseProgress progress)
                throws IOException, ExecutionException, InterruptedException {
            // Most primes a segment can hold (Montgomery-Vaughan: 2y / ln y),
            // times the longest "prime|" entry, plus room for 8-byte stores.
            long length = Math.max(3, Math.min(config.segmentSize, upper + 1));
            long mostPrimes = Math.min(length, (long) (2 * length / Math.log(length))) + 16;
            int capacity = Math.toIntExact(mostPrimes * (Long.toString(upper).length() + 1) + 64);

            ThreadLocal<SegmentSieve> sieves =
                    ThreadLocal.withInitial(() -> new SegmentSieve(largePrimes));
            ExecutorService pool = Executors.newFixedThreadPool(workers);
            try {
                ArrayDeque<Future<Chunk>> pending = new ArrayDeque<>();
                long submitted = 0;
                // Two segments per worker in flight keeps memory use bounded.
                while (submitted < Math.min(segments, 2L * workers)) {
                    Chunk chunk = new Chunk(capacity, config.compress());
                    pending.add(submit(pool, sieves, submitted++, upper, chunk));
                }
                while (!pending.isEmpty()) {
                    Chunk chunk = pending.remove().get();
                    long before = writer.written;
                    boolean complete = writer.write(chunk);
                    progress.update(writer.written - before);
                    if (complete) {
                        break;
                    }
                    if (submitted < segments) {
                        pending.add(submit(pool, sieves, submitted++, upper, chunk));
                    }
                }
            } finally {
                pool.shutdownNow();
            }
        }

        private Future<Chunk> submit(ExecutorService pool, ThreadLocal<SegmentSieve> sieves,
                long index, long upper, Chunk chunk) {
            long low = index * config.segmentSize;
            long high = Math.min(low + config.segmentSize, upper + 1);
            return pool.submit(() -> {
                sieves.get().sieve(low, high, chunk);
                if (chunk.packed != null) {
                    chunk.packedLength = Gzip.compress(chunk.data, chunk.length, chunk.packed);
                }
                return chunk;
            });
        }
    }
}
