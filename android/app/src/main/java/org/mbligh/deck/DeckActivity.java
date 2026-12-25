package org.mbligh.deck;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.print.PrintManager;
import android.text.InputType;
import android.view.Gravity;
import android.view.WindowInsets;
import android.webkit.CookieManager;
import android.webkit.SslErrorHandler;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebMessage;
import android.webkit.WebMessagePort;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;
import android.window.OnBackInvokedDispatcher;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.util.HashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.net.URI;
import java.net.URISyntaxException;
import java.util.Locale;

public final class DeckActivity extends Activity {
    private static final int OPEN_OPML = 1;
    static final int SAVE_EXPORT = 2;
    private static final int BACKGROUND = Color.rgb(21, 23, 25);

    interface LocalReader {
        String request(String payload) throws IOException;
    }

    // One serialized client across activity recreation. No listening socket.
    private static final ExecutorService REQUESTS = Executors.newSingleThreadExecutor();
    private static final String LOCAL = "https://deck.invalid";
    private LocalReader local;
    private FrameLayout root;
    private WebView web;
    private WebMessagePort port;
    private String origin;
    private ValueCallback<Uri[]> fileChooser;
    private DeckExport exporter;
    private boolean goingBack;

    @Override
    public void onCreate(Bundle state) {
        super.onCreate(state);
        root = new FrameLayout(this);
        root.setBackgroundColor(BACKGROUND);
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                var padding = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                view.setPadding(padding.left, padding.top, padding.right, padding.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(root);
        exporter = new DeckExport(this);
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::goBack);
        }
        if (getApplication() instanceof LocalReader reader) {
            local = reader;
            origin = LOCAL;
        } else {
            origin = getPreferences(MODE_PRIVATE).getString("origin", null);
        }
        if (origin == null) showConnectionScreen("Enter the address of your Deck server.");
        else connect();
    }

    private int dp(int pixels) {
        return Math.round(pixels * getResources().getDisplayMetrics().density);
    }

    private void showConnectionScreen(String message) {
        closeWeb();
        LinearLayout panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setPadding(dp(24), dp(24), dp(24), dp(24));
        FrameLayout.LayoutParams layout = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.CENTER);
        root.addView(panel, layout);
        TextView title = new TextView(this);
        title.setText(R.string.app_name);
        title.setTextSize(28);
        panel.addView(title);
        TextView status = new TextView(this);
        status.setText(message);
        status.setTextSize(16);
        status.setPadding(0, dp(10), 0, dp(12));
        panel.addView(status);
        if (origin != null) {
            Button retry = new Button(this);
            retry.setText(R.string.retry);
            retry.setOnClickListener(view -> connect());
            panel.addView(retry);
        }
        if (local != null) return;
        Button settings = new Button(this);
        settings.setText(origin == null ? "Set server address" : "Change server address");
        settings.setOnClickListener(view -> serverSettings());
        panel.addView(settings);
    }

    private void serverSettings() {
        EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setSingleLine();
        input.setHint("http://slagg:8788");
        input.setText(origin);
        input.selectAll();
        FrameLayout container = new FrameLayout(this);
        container.setPadding(dp(24), dp(4), dp(24), 0);
        container.addView(input);
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle("Deck server")
                .setMessage("Enter the dashboard address you use on your LAN or VPN.")
                .setView(container)
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Connect", null)
                .create();
        dialog.setOnShowListener(ignored -> dialog.getButton(AlertDialog.BUTTON_POSITIVE)
                .setOnClickListener(view -> {
                    try {
                        origin = serverOrigin(input.getText().toString().trim());
                    } catch (IllegalArgumentException error) {
                        input.setError("Enter an HTTP or HTTPS server address, e.g. http://slagg:8788");
                        return;
                    }
                    getPreferences(MODE_PRIVATE).edit().putString("origin", origin).apply();
                    dialog.dismiss();
                    connect();
                }));
        dialog.show();
    }

    static String serverOrigin(String address) {
        try {
            URI uri = new URI(address);
            String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
            if ((!scheme.equals("http") && !scheme.equals("https"))
                    || uri.getHost() == null || uri.getRawUserInfo() != null
                    || uri.getRawQuery() != null || uri.getRawFragment() != null
                    || (!uri.getRawPath().isEmpty() && !uri.getRawPath().equals("/"))
                    || uri.getPort() == 0 || uri.getPort() > 65535
                    || uri.getRawAuthority().endsWith(":"))
                throw new IllegalArgumentException("Invalid Deck server address");
            int port = uri.getPort();
            if (port == (scheme.equals("https") ? 443 : 80)) port = -1;
            return new URI(scheme, null, uri.getHost().toLowerCase(Locale.ROOT), port,
                    null, null, null).toASCIIString();
        } catch (URISyntaxException error) {
            throw new IllegalArgumentException("Invalid Deck server address", error);
        }
    }

    private WebResourceResponse localAsset(String url) {
        String file;
        String type;
        switch (url) {
            case LOCAL + "/mobile" -> { file = "index.html"; type = "text/html"; }
            case LOCAL + "/style.css" -> { file = "style.css"; type = "text/css"; }
            case LOCAL + "/app.js" -> { file = "app.js"; type = "text/javascript"; }
            case LOCAL + "/favicon.png" -> { file = "favicon.png"; type = "image/png"; }
            default -> { return new WebResourceResponse("text/plain", "utf-8", null); }
        }
        try {
            var headers = new HashMap<String, String>();
            headers.put("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                    + "style-src 'self' 'unsafe-inline'; img-src https:; base-uri 'none'");
            headers.put("Cache-Control", "no-store");
            return new WebResourceResponse(type, "utf-8", 200, "OK", headers, getAssets().open(file));
        } catch (IOException error) {
            return new WebResourceResponse("text/plain", "utf-8", null);
        }
    }

    private void connect() {
        closeWeb();
        String page = origin + "/mobile";
        web = new WebView(this);
        web.setBackgroundColor(BACKGROUND);
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setSupportZoom(true);
        settings.setBuiltInZoomControls(true);
        settings.setDisplayZoomControls(false);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                if (local == null || !"deck.invalid".equals(request.getUrl().getHost())) return null;
                return localAsset(request.getUrl().toString());
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                if (!request.isForMainFrame() || page.equals(request.getUrl().toString())) return false;
                if (request.hasGesture()) openLink(request.getUrl().toString());
                else connectionFailed(view, "The server redirected away from its Deck address.");
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame())
                    connectionFailed(view, local != null ? "Unable to open the built-in reader." :
                            "Unable to reach " + origin + ". Check your LAN or VPN connection.");
            }

            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                handler.cancel();
                if (page.equals(error.getUrl()))
                    connectionFailed(view, "The Deck server’s TLS certificate could not be verified.");
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse error) {
                if (request.isForMainFrame()) {
                    int status = error.getStatusCode();
                    connectionFailed(view, status == 404
                            ? "The server does not have the mobile Deck page. Update the Deck dashboard."
                            : "The Deck server returned HTTP " + status + ".");
                }
            }

            @Override
            public boolean onRenderProcessGone(WebView view, android.webkit.RenderProcessGoneDetail detail) {
                if (web == view) showConnectionScreen("The Deck reader closed. Reconnect to continue.");
                return true;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (web != view || !page.equals(url)) return;
                view.evaluateJavascript(
                        "document.querySelector('#deck.mobile') !== null && typeof mobileBack === 'function'",
                        result -> {
                            if (web != view || port != null) return;
                            if ("true".equals(result)) connectActions(view);
                            else connectionFailed(view, "This page is not a compatible Deck dashboard.");
                        });
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                            FileChooserParams params) {
                cancelFileChooser();
                fileChooser = callback;
                Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT)
                        .addCategory(Intent.CATEGORY_OPENABLE)
                        .setType("*/*");
                try {
                    startActivityForResult(intent, OPEN_OPML);
                } catch (ActivityNotFoundException error) {
                    cancelFileChooser();
                    notifyUser("No file picker is available.");
                }
                return true;
            }
        });
        root.addView(web, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        web.loadUrl(page);
    }

    private void connectionFailed(WebView view, String message) {
        // Defer disposal until WebView has finished delivering its callback.
        root.post(() -> {
            if (view == web) showConnectionScreen(message);
        });
    }

    private void connectActions(WebView view) {
        WebMessagePort[] channel = view.createWebMessageChannel();
        port = channel[0];
        port.setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
            @Override
            public void onMessage(WebMessagePort source, WebMessage message) {
                if (view == web && source == port && (origin + "/mobile").equals(view.getUrl()))
                    dispatchAction(view, message.getData());
            }
        });
        view.postWebMessage(new WebMessage("deck-android", new WebMessagePort[]{channel[1]}),
                Uri.parse(origin));
    }

    private void dispatchAction(WebView view, String payload) {
        if (payload == null || payload.length() > 16384) return;
        try {
            JSONObject action = new JSONObject(payload);
            switch (action.optString("action")) {
                case "reader" -> {
                    if (local == null || !action.has("id")) return;
                    WebMessagePort reply = port;
                    REQUESTS.execute(() -> {
                        String response;
                        try {
                            response = local.request(payload);
                        } catch (IOException | RuntimeException error) {
                            response = "{\"id\":" + action.optInt("id") +
                                    ",\"error\":\"Unable to start the Atlas reader. Check the Play build.\"}";
                        }
                        WebMessage result = new WebMessage(response);
                        runOnUiThread(() -> {
                            if (view == web && port == reply) reply.postMessage(result);
                        });
                    });
                }
                case "settings" -> { if (local == null) serverSettings(); }
                case "open" -> openLink(action.optString("url"));
                case "print" -> {
                    PrintManager manager = getSystemService(PrintManager.class);
                    String title = DeckExport.filename(action.optString("title"));
                    if (manager != null) manager.print(title, view.createPrintDocumentAdapter(title), null);
                }
                case "opml", "pdf" -> { if (local == null) exporter.request(origin, action); }
                default -> { }
            }
        } catch (JSONException ignored) {
            // Ignore messages outside the Deck page's command format.
        }
    }

    private void openLink(String value) {
        Uri uri = Uri.parse(value);
        String scheme = uri.getScheme();
        if (!"https".equals(scheme) && !"http".equals(scheme)) return;
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE));
        } catch (ActivityNotFoundException error) {
            notifyUser("No browser is available.");
        }
    }

    private void goBack() {
        WebView current = web;
        if (current == null) {
            finish();
        } else if (!goingBack) {
            goingBack = true;
            current.evaluateJavascript("typeof mobileBack === 'function' && mobileBack()", result -> {
                goingBack = false;
                if (current == web && !"true".equals(result)) finish();
            });
        }
    }

    // Android 13+ uses the platform dispatcher registered in onCreate.
    @Override
    @SuppressLint("GestureBackNavigation")
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (Build.VERSION.SDK_INT < 33) goBack();
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        Uri uri = result == RESULT_OK && data != null ? data.getData() : null;
        if (uri != null && !"content".equals(uri.getScheme())) uri = null;
        if (request == OPEN_OPML && fileChooser != null) {
            ValueCallback<Uri[]> callback = fileChooser;
            fileChooser = null;
            callback.onReceiveValue(uri == null ? null : new Uri[]{uri});
        } else if (request == SAVE_EXPORT) {
            exporter.save(uri);
        }
    }

    void notifyUser(String message) {
        if (!isDestroyed()) Toast.makeText(this, message, Toast.LENGTH_LONG).show();
    }

    private void cancelFileChooser() {
        if (fileChooser == null) return;
        ValueCallback<Uri[]> callback = fileChooser;
        fileChooser = null;
        callback.onReceiveValue(null);
    }

    private void closeWeb() {
        cancelFileChooser();
        if (port != null) {
            port.close();
            port = null;
        }
        WebView previous = web;
        web = null;
        root.removeAllViews();
        if (previous != null) previous.destroy();
    }

    @Override
    protected void onDestroy() {
        closeWeb();
        exporter.close();
        super.onDestroy();
    }
}
