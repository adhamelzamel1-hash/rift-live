package org.adham.riftlive;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.speech.tts.TextToSpeech;
import android.text.InputType;
import android.view.View;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.SocketTimeoutException;
import java.util.ArrayDeque;
import java.util.Locale;

public class MainActivity extends Activity {
    // 127.0.0.1 works while USB is plugged in and "adb reverse" is set;
    // otherwise the bridge is found by broadcast, so no address is typed.
    private static final String USB_URL = "http://127.0.0.1:8080/";
    private static final String LAN_URL = "http://192.168.100.88:8080/";
    private static final String PREFS = "rift";
    private static final String KEY_PC = "pc";
    private static final int DISCOVERY_PORT = 48899;

    private WebView web;
    private int step = -1;
    private boolean loadFailed;
    private boolean asking;
    private String pcUrl;
    // the bridge may start after the tablet, so keep retrying instead of
    // parking on the error page until the app is killed
    private final Handler retryHandler = new Handler(Looper.getMainLooper());
    private final Runnable retryTask = this::retry;
    // Android's WebView cannot speak, but the device can: the page calls
    // RiftTTS.speak(text) and the tablet's own engine reads it out.
    private TextToSpeech tts;
    private boolean ttsReady;
    private String wantLang = "en";
    private int uttSeq;
    private float ttsVol = 1.0f;
    private final ArrayDeque<String> pendingLines = new ArrayDeque<>();

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        getWindow().setStatusBarColor(Color.BLACK);
        getWindow().setNavigationBarColor(Color.BLACK);

        web = new WebView(this);
        web.setBackgroundColor(Color.parseColor("#0b0f14"));

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);

        web.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req != null && req.isForMainFrame()) {
                    fallback(view);
                }
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest req,
                                            android.webkit.WebResourceResponse res) {
                if (req != null && req.isForMainFrame()) {
                    fallback(view);
                }
            }
        });

        web.addJavascriptInterface(new TtsBridge(), "RiftTTS");
        tts = new TextToSpeech(this, status -> {
            ttsReady = status == TextToSpeech.SUCCESS;
            if (!ttsReady) return;
            applyLang();
            String line;
            while ((line = pendingLines.poll()) != null) speakNow(line);
        });

        pcUrl = getSharedPreferences(PREFS, MODE_PRIVATE).getString(KEY_PC, null);

        setContentView(web);
        hideBars();
        nextStep();
    }

    /** USB, then the saved address, then the broadcast search, then the old LAN address. */
    private void nextStep() {
        retryHandler.removeCallbacks(retryTask);
        loadFailed = false;
        step++;
        switch (step) {
            case 0:
                web.loadUrl(USB_URL);
                return;
            case 1:
                if (pcUrl != null && !pcUrl.equals(USB_URL)) {
                    web.loadUrl(pcUrl);
                    return;
                }
                nextStep();
                return;
            case 2:
                discoverThenLoad();
                return;
            case 3:
                web.loadUrl(LAN_URL);
                return;
            default:
                showCannotReach();
        }
    }

    private void retry() {
        step = -1;
        nextStep();
    }

    private void discoverThenLoad() {
        new Thread(() -> {
            final String found = discoverPc();
            runOnUiThread(() -> {
                if (found != null && !isFinishing()) {
                    loadFailed = false;
                    web.loadUrl(found);
                } else {
                    nextStep();
                }
            });
        }).start();
    }

    /** The bridge answers "RIFTLIVE <port>" to a broadcast on the local network. */
    private String discoverPc() {
        DatagramSocket sock = null;
        try {
            sock = new DatagramSocket();
            sock.setBroadcast(true);
            byte[] probe = "RIFTLIVE?".getBytes("UTF-8");
            sock.send(new DatagramPacket(probe, probe.length,
                    InetAddress.getByName("255.255.255.255"), DISCOVERY_PORT));
            sock.setSoTimeout(300);
            byte[] buf = new byte[128];
            long until = System.currentTimeMillis() + 1500;
            while (System.currentTimeMillis() < until) {
                DatagramPacket p = new DatagramPacket(buf, buf.length);
                try {
                    sock.receive(p);
                } catch (SocketTimeoutException e) {
                    continue;
                }
                String msg = new String(buf, 0, p.getLength(), "UTF-8");
                if (msg.startsWith("RIFTLIVE ")) {
                    String port = msg.substring(9).trim();
                    if (port.matches("\\d{1,5}")) {
                        return "http://" + p.getAddress().getHostAddress() + ":" + port + "/";
                    }
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (sock != null) sock.close();
        }
        return null;
    }

    private void applyLang() {
        if (tts == null) return;
        Locale loc = Locale.US;
        if ("ar".equals(wantLang)) {
            loc = new Locale("ar", "SA");
            if (tts.isLanguageAvailable(loc) < TextToSpeech.LANG_AVAILABLE) {
                loc = new Locale("ar");
            }
        }
        int r = tts.setLanguage(loc);
        if (r == TextToSpeech.LANG_MISSING_DATA || r == TextToSpeech.LANG_NOT_SUPPORTED) {
            tts.setLanguage(Locale.US);  // no Arabic voice installed
        }
    }

    private void speakNow(String text) {
        if (tts == null) return;
        // FLUSH: a new line replaces whatever the engine is saying right now
        Bundle params = new Bundle();
        params.putFloat(TextToSpeech.Engine.KEY_PARAM_VOLUME, ttsVol);
        tts.speak(text, TextToSpeech.QUEUE_FLUSH, params, "rift" + (++uttSeq));
    }

    private void stopSpeech() {
        pendingLines.clear();
        if (tts != null) tts.stop();
    }

    private class TtsBridge {
        @JavascriptInterface
        public void speak(String text) {
            if (text == null) return;
            final String line = text.trim();
            if (line.isEmpty()) return;
            runOnUiThread(() -> {
                if (ttsReady) {
                    speakNow(line);
                } else {
                    pendingLines.clear();
                    pendingLines.add(line);
                }
            });
        }

        @JavascriptInterface
        public void stop() {
            runOnUiThread(() -> stopSpeech());
        }

        @JavascriptInterface
        public void lang(String code) {
            runOnUiThread(() -> {
                wantLang = "ar".equals(code) ? "ar" : "en";
                if (ttsReady) applyLang();
            });
        }

        @JavascriptInterface
        public void vol(double v) {
            final float f = (float) Math.max(0.0, Math.min(1.0, v));
            runOnUiThread(() -> ttsVol = f);
        }

        @JavascriptInterface
        public boolean ready() {
            return ttsReady;
        }
    }

    private void fallback(WebView view) {
        if (loadFailed) return;      // one failure per attempted address
        loadFailed = true;
        nextStep();
    }

    private void showCannotReach() {
        web.loadDataWithBaseURL(null,
            "<html><body style='background:#0b0f14;color:#e8eef7;font:16px sans-serif;"
            + "text-align:center;padding:48px 24px'>"
            + "<h2>Can't reach the PC</h2>"
            + "<p>Start <b>RiftLive.exe</b> on the PC and allow it through the firewall,"
            + "<br>then type the address it shows (like 192.168.1.20:8080).</p></body></html>",
            "text/html", "utf-8", null);
        askPcAddress();
        retryHandler.postDelayed(retryTask, 6000);
    }

    /** The one thing a shared APK cannot guess is where the PC lives. */
    private void askPcAddress() {
        if (asking) return;
        asking = true;
        final EditText et = new EditText(this);
        et.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        et.setHint("192.168.1.20:8080");
        if (pcUrl != null) {
            et.setText(pcUrl);
            et.setSelection(et.getText().length());
        }
        AlertDialog d = new AlertDialog.Builder(this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
            .setTitle("Connect to your PC")
            .setMessage("Rift Live normally finds the PC by itself. If it did not: run RiftLive.exe on the PC (same Wi-Fi, firewall allowed) and type the address it shows.")
            .setView(et)
            .setPositiveButton("Connect", (x, y) -> {
                String url = normAddr(et.getText().toString());
                if (url == null) return;
                pcUrl = url;
                getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_PC, pcUrl).apply();
                step = 1;
                loadFailed = false;
                web.loadUrl(url);
            })
            .setNegativeButton("Cancel", null)
            .create();
        d.setOnDismissListener(x -> asking = false);
        d.show();
        if (d.getWindow() != null) {
            d.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_VISIBLE);
        }
    }

    /** "192.168.1.20" -> "http://192.168.1.20:8080/"; keeps a typed port or scheme. */
    private static String normAddr(String raw) {
        String s = raw == null ? "" : raw.trim();
        if (s.isEmpty()) return null;
        if (!s.contains("://")) s = "http://" + s;
        int host = s.indexOf("://") + 3;
        int slash = s.indexOf('/', host);
        String base = slash < 0 ? s : s.substring(0, slash);
        if (base.indexOf(':', host) < 0) base += ":8080";
        return base + "/";
    }

    private void hideBars() {
        getWindow().getDecorView().setSystemUiVisibility(
            View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
            | View.SYSTEM_UI_FLAG_FULLSCREEN
            | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
            | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
            | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideBars();
    }

    @Override
    protected void onDestroy() {
        retryHandler.removeCallbacksAndMessages(null);
        if (tts != null) {
            tts.stop();
            tts.shutdown();
            tts = null;
        }
        if (web != null) web.destroy();
        super.onDestroy();
    }
}
