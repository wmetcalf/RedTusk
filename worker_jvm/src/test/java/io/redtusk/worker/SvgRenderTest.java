package io.redtusk.worker;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import javax.imageio.ImageIO;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import static org.junit.jupiter.api.Assertions.*;

class SvgRenderTest {
    private void render(Path dir, int width, int height) throws Exception {
        Path src = dir.resolve("input.svg");
        Files.writeString(src, "<svg xmlns='http://www.w3.org/2000/svg' width='" + width +
            "' height='" + height + "'><rect width='200' height='100'/></svg>");
        var root = new EntryResult("/", null, 0, "image/svg+xml", Files.size(src),
            null, null, null, false, null, null, null, Map.of(), null, null, null, null, null);
        Main.tryGenerateRootThumbnail(new ParseResult(List.of(root), List.of(), null), src.toFile(), dir);
        assertEquals(256, ImageIO.read(dir.resolve("thumbnail.jpg").toFile()).getWidth());
    }

    @Test void nativeSizeAndPreview(@TempDir Path dir) throws Exception {
        render(dir, 1000, 400);
        var image = ImageIO.read(dir.resolve("render.png").toFile());
        assertEquals(1000, image.getWidth());
        assertEquals(400, image.getHeight());
    }

    @Test void overBudgetStillHasPreview(@TempDir Path dir) throws Exception {
        render(dir, 4000, 3000);
        assertFalse(Files.exists(dir.resolve("render.png")));
    }
}
