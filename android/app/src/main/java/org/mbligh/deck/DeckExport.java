package org.mbligh.deck;

import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.webkit.CookieManager;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

final class DeckExport {
    private static final long FILE_LIMIT = 48 * 1024 * 1024;
    private final DeckActivity activity;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private boolean exporting;
    private File pendingFile;

    DeckExport(DeckActivity activity) {
        this.activity = activity;
    }

    static String filename(String title) {
        String safe = title.replaceAll("[\\p{Cntrl}<>:\"/\\\\|?*]", "_").trim();
        if (safe.isEmpty()) return "Article";
        return safe.substring(0, safe.offsetByCodePoints(0,
                Math.min(120, safe.codePointCount(0, safe.length()))));
    }

    void request(String origin, JSONObject action) throws JSONException {
        if (exporting) {
            activity.notifyUser("An export is already in progress.");
            return;
        }
        boolean pdf = action.optString("action").equals("pdf");
        String address = origin + (pdf ? "/api/pdf" : "/api/opml");
        String mime = pdf ? "application/pdf" : "text/x-opml";
        String name = pdf ? filename(action.optString("title")) + ".pdf" : "deck.opml";
        byte[] body = null;
        if (pdf) {
            String id = action.optString("id");
            String paper = action.optString("paper");
            if (!id.matches("[a-fA-F0-9]{24}") || (!paper.equals("Letter") && !paper.equals("A4"))) return;
            body = new JSONObject().put("id", id).put("paper", paper).toString().getBytes(StandardCharsets.UTF_8);
        }
        byte[] content = body;
        String cookies = CookieManager.getInstance().getCookie(address);
        exporting = true;
        activity.notifyUser(pdf ? "Preparing PDF…" : "Preparing OPML export…");
        worker.execute(() -> {
            try {
                File file = fetch(address, origin, cookies, mime, content);
                activity.runOnUiThread(() -> chooseLocation(file, mime, name));
            } catch (IOException error) {
                activity.runOnUiThread(() -> {
                    exporting = false;
                    activity.notifyUser("Export failed. " + error.getMessage());
                });
            }
        });
    }

    private File fetch(String address, String origin, String cookies, String mime, byte[] body) throws IOException {
        HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
        connection.setConnectTimeout(10000);
        connection.setReadTimeout(90000);
        connection.setInstanceFollowRedirects(false);
        if (cookies != null) connection.setRequestProperty("Cookie", cookies);
        File file = null;
        boolean completed = false;
        try {
            if (body != null) {
                connection.setRequestMethod("POST");
                connection.setRequestProperty("Content-Type", "application/json");
                connection.setRequestProperty("Origin", origin);
                connection.setDoOutput(true);
                connection.setFixedLengthStreamingMode(body.length);
                try (OutputStream output = connection.getOutputStream()) {
                    output.write(body);
                }
            }
            int status = connection.getResponseCode();
            if (status != 200) throw new IOException("The Deck server returned HTTP " + status + ".");
            String contentType = connection.getContentType();
            if (contentType == null || !contentType.split(";", 2)[0].trim().equalsIgnoreCase(mime))
                throw new IOException("The server returned an unexpected file type.");
            file = File.createTempFile("deck-export-", ".tmp", activity.getCacheDir());
            try (InputStream input = connection.getInputStream();
                 OutputStream output = new FileOutputStream(file)) {
                copy(input, output);
            }
            completed = true;
            return file;
        } finally {
            connection.disconnect();
            if (!completed && file != null) file.delete();
        }
    }

    private void chooseLocation(File file, String mime, String name) {
        if (activity.isDestroyed() || activity.isFinishing()) {
            file.delete();
            return;
        }
        pendingFile = file;
        Intent picker = new Intent(Intent.ACTION_CREATE_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE)
                .setType(mime)
                .putExtra(Intent.EXTRA_TITLE, name);
        try {
            activity.startActivityForResult(picker, DeckActivity.SAVE_EXPORT);
        } catch (ActivityNotFoundException error) {
            save(null);
            activity.notifyUser("No file picker is available.");
        }
    }

    void save(Uri destination) {
        File file = pendingFile;
        pendingFile = null;
        if (file == null) return;
        if (destination == null) {
            file.delete();
            exporting = false;
            return;
        }
        worker.execute(() -> {
            String status;
            try (InputStream input = new FileInputStream(file);
                 OutputStream output = activity.getContentResolver().openOutputStream(destination, "w")) {
                if (output == null) throw new IOException("The selected folder is unavailable.");
                copy(input, output);
                status = "Export saved.";
            } catch (IOException | SecurityException error) {
                status = "Could not write the export.";
            } finally {
                file.delete();
            }
            String message = status;
            activity.runOnUiThread(() -> {
                exporting = false;
                activity.notifyUser(message);
            });
        });
    }

    private static void copy(InputStream input, OutputStream output) throws IOException {
        byte[] buffer = new byte[16384];
        long total = 0;
        int count;
        while ((count = input.read(buffer)) != -1) {
            total += count;
            if (total > FILE_LIMIT) throw new IOException("The export exceeds 48 MiB.");
            output.write(buffer, 0, count);
        }
    }

    void close() {
        if (pendingFile != null) pendingFile.delete();
        worker.shutdown();
    }
}
