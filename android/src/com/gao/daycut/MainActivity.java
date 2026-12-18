package com.gao.daycut;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import android.media.MediaMetadataRetriever;
import android.media.MediaMuxer;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.webkit.JavascriptInterface;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/** DayCut·烛龙 Android v1.1.1: WebView editor + native local export.
 *  Export is a lossless trim/remux (MediaExtractor/MediaMuxer, no FFmpeg
 *  binary bundled) plus a sidecar SRT. Multi-track compositing, effects
 *  and subtitle burn-in remain desktop features. */
public class MainActivity extends Activity {
    private static final int PICK = 41;
    private WebView web;
    private File mediaFile;
    private String mediaName = "";

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        web.setWebViewClient(new WebViewClient());
        web.addJavascriptInterface(new Bridge(), "DayCut");
        setContentView(web);
        web.loadUrl("file:///android_asset/index.html");
        // Automated real-device verification hook (adb am start --es test_*):
        // imports a pushed file, adds the subtitle and exports, same code
        // path as the buttons. Not exposed to web content.
        Intent it = getIntent();
        if (it != null && it.hasExtra("test_media")) {
            final String path = it.getStringExtra("test_media");
            final String sub = it.getStringExtra("test_subtitle");
            web.postDelayed(() -> {
                try {
                    importFile(new File(path), new File(path).getName());
                    exportClip(0, 0, sub == null ? "烛龙字幕" : sub, 0, 2);
                } catch (Exception e) {
                    status("测试导入失败：" + e.getMessage());
                }
            }, 1200);
        }
    }

    private void status(String msg) {
        runOnUiThread(() -> web.evaluateJavascript(
                "status(" + JSONObject.quote(msg) + ")", null));
    }

    private void importFile(File src, String name) throws Exception {
        File dir = new File(getFilesDir(), "media");
        if (!dir.exists()) dir.mkdirs();
        String safe = name.replaceAll("[^A-Za-z0-9._\\-\\u4e00-\\u9fa5]", "_");
        File dst = new File(dir, System.currentTimeMillis() + "-" + safe);
        try (InputStream in = new FileInputStream(src);
             OutputStream out = new FileOutputStream(dst)) {
            byte[] buf = new byte[1 << 16]; int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
        }
        mediaFile = dst; mediaName = name;
        double dur = duration(dst);
        runOnUiThread(() -> web.evaluateJavascript("setMedia("
                + JSONObject.quote(name) + ","
                + JSONObject.quote("file://" + dst.getAbsolutePath()) + ","
                + dur + ")", null));
        status("已导入并自动上轨 V1：" + name);
    }

    private double duration(File f) {
        MediaMetadataRetriever r = new MediaMetadataRetriever();
        try {
            r.setDataSource(f.getAbsolutePath());
            String d = r.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION);
            return d == null ? 0 : Long.parseLong(d) / 1000.0;
        } catch (Exception e) { return 0; }
        finally { try { r.release(); } catch (Exception ignored) {} }
    }

    @Override protected void onActivityResult(int req, int res, Intent data) {
        super.onActivityResult(req, res, data);
        if (req != PICK || res != RESULT_OK || data == null || data.getData() == null) return;
        Uri uri = data.getData();
        new Thread(() -> {
            try {
                File dir = new File(getFilesDir(), "media");
                if (!dir.exists()) dir.mkdirs();
                File dst = new File(dir, System.currentTimeMillis() + "-import.mp4");
                try (InputStream in = getContentResolver().openInputStream(uri);
                     OutputStream out = new FileOutputStream(dst)) {
                    if (in == null) throw new Exception("无法读取所选文件");
                    byte[] buf = new byte[1 << 16]; int n;
                    while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
                }
                // Reuse importFile bookkeeping without double-copying content:
                mediaFile = dst; mediaName = "导入视频.mp4";
                double dur = duration(dst);
                runOnUiThread(() -> web.evaluateJavascript("setMedia("
                        + JSONObject.quote(mediaName) + ","
                        + JSONObject.quote("file://" + dst.getAbsolutePath()) + ","
                        + dur + ")", null));
                status("已导入并自动上轨 V1");
            } catch (Exception e) { status("导入失败：" + e.getMessage()); }
        }).start();
    }

    private String ts(double sec) {
        long ms = Math.max(0, Math.round(sec * 1000));
        return String.format(Locale.US, "%02d:%02d:%02d,%03d",
                ms / 3600000, ms / 60000 % 60, ms / 1000 % 60, ms % 1000);
    }

    private void exportClip(double start, double end, String sub,
                            double ss, double se) {
        if (mediaFile == null) { status("先导入视频"); return; }
        new Thread(() -> {
            File tmp = new File(getCacheDir(), "daycut-export.mp4");
            try {
                long bytes = trimRemux(mediaFile, tmp, start, end);
                String stamp = new SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US)
                        .format(new Date());
                String base = "DayCut-" + stamp;
                saveToMovies(tmp, base + ".mp4", "video/mp4");
                String srt = "1\n" + ts(ss) + " --> " + ts(Math.max(se, ss + 0.1))
                        + "\n" + (sub == null ? "" : sub) + "\n";
                File srtFile = new File(getCacheDir(), base + ".srt");
                try (OutputStream o = new FileOutputStream(srtFile)) {
                    o.write(srt.getBytes(StandardCharsets.UTF_8));
                }
                saveToMovies(srtFile, base + ".srt", "application/x-subrip");
                status("导出完成：Movies/DayCut/" + base + ".mp4（" + bytes
                        + "B）+ 同名字幕 SRT");
            } catch (Exception e) {
                status("导出失败：" + e.getMessage());
            }
        }).start();
    }

    private long trimRemux(File src, File dst, double start, double end)
            throws Exception {
        MediaExtractor ex = new MediaExtractor();
        MediaMuxer mux = null;
        try {
            ex.setDataSource(src.getAbsolutePath());
            mux = new MediaMuxer(dst.getAbsolutePath(),
                    MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            int tracks = ex.getTrackCount();
            int[] map = new int[tracks];
            for (int i = 0; i < tracks; i++) {
                MediaFormat f = ex.getTrackFormat(i);
                String mime = f.getString(MediaFormat.KEY_MIME);
                if (mime != null && (mime.startsWith("video/") || mime.startsWith("audio/"))) {
                    ex.selectTrack(i);
                    map[i] = mux.addTrack(f);
                } else map[i] = -1;
            }
            long startUs = Math.max(0, (long) (start * 1_000_000));
            long endUs = end > start ? (long) (end * 1_000_000) : Long.MAX_VALUE;
            if (startUs > 0) ex.seekTo(startUs, MediaExtractor.SEEK_TO_PREVIOUS_SYNC);
            mux.start();
            ByteBuffer buf = ByteBuffer.allocate(1 << 20);
            android.media.MediaCodec.BufferInfo info =
                    new android.media.MediaCodec.BufferInfo();
            long firstPts = -1;
            while (true) {
                int track = ex.getSampleTrackIndex();
                if (track < 0) break;
                long pts = ex.getSampleTime();
                if (pts > endUs) break;
                int size = ex.readSampleData(buf, 0);
                if (size < 0) break;
                if (map[track] >= 0 && pts >= startUs - 2_000_000) {
                    if (firstPts < 0) firstPts = pts;
                    info.offset = 0; info.size = size;
                    info.presentationTimeUs = Math.max(0, pts - firstPts);
                    info.flags = ex.getSampleFlags();
                    mux.writeSampleData(map[track], buf, info);
                }
                if (!ex.advance()) break;
            }
            mux.stop();
            return dst.length();
        } finally {
            ex.release();
            if (mux != null) mux.release();
        }
    }

    private void saveToMovies(File src, String name, String mime) throws Exception {
        if (Build.VERSION.SDK_INT >= 29) {
            ContentValues v = new ContentValues();
            v.put(MediaStore.MediaColumns.DISPLAY_NAME, name);
            v.put(MediaStore.MediaColumns.MIME_TYPE, mime);
            v.put(MediaStore.MediaColumns.RELATIVE_PATH,
                    Environment.DIRECTORY_MOVIES + "/DayCut");
            Uri uri = getContentResolver().insert(
                    MediaStore.Video.Media.EXTERNAL_CONTENT_URI, v);
            if (uri == null) throw new Exception("无法创建相册文件 " + name);
            try (InputStream in = new FileInputStream(src);
                 OutputStream out = getContentResolver().openOutputStream(uri)) {
                if (out == null) throw new Exception("无法写入 " + name);
                byte[] buf = new byte[1 << 16]; int n;
                while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            }
        } else {
            File dir = new File(Environment.getExternalStoragePublicDirectory(
                    Environment.DIRECTORY_MOVIES), "DayCut");
            if (!dir.exists()) dir.mkdirs();
            try (InputStream in = new FileInputStream(src);
                 OutputStream out = new FileOutputStream(new File(dir, name))) {
                byte[] buf = new byte[1 << 16]; int n;
                while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            }
        }
    }

    public class Bridge {
        @JavascriptInterface public void pick() {
            runOnUiThread(() -> {
                Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT);
                i.setType("video/*");
                i.addCategory(Intent.CATEGORY_OPENABLE);
                startActivityForResult(i, PICK);
            });
        }
        @JavascriptInterface public void exportClip(double s, double e,
                String sub, double ss, double se) {
            MainActivity.this.exportClip(s, e, sub, ss, se);
        }
    }

    static class JSONObject {
        static String quote(String s) {
            if (s == null) return "\"\"";
            return "\"" + s.replace("\\", "\\\\").replace("\"", "\\\"")
                    .replace("\n", "\\n").replace("\r", "\\r") + "\"";
        }
    }
}
