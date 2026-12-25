package org.mbligh.deck;

import android.app.Application;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;

// Only packaged in the internal Play build. The worker owns the Python client.
public final class AtlasApplication extends Application implements DeckActivity.LocalReader {
    private PyObject client;

    @Override
    public String request(String payload) throws IOException {
        if (client == null) {
            if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
            try (InputStream stream = getAssets().open("deck-password");
                 ByteArrayOutputStream buffer = new ByteArrayOutputStream()) {
                byte[] bytes = new byte[1024];
                int count;
                while ((count = stream.read(bytes)) != -1) buffer.write(bytes, 0, count);
                if (buffer.size() == 0) throw new IOException("Unconfigured build");
                client = Python.getInstance().getModule("atlas_reader").callAttr(
                        "Client", buffer.toString(StandardCharsets.UTF_8.name()));
            }
        }
        return client.callAttr("request", payload).toString();
    }
}
