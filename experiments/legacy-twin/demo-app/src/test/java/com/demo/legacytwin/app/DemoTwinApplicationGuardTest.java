package com.demo.legacytwin.app;

import org.junit.Test;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;
import java.util.Properties;

import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

/**
 * 验证安全门禁在 DemoTwinApplication.start() 启动链路中真实生效（N2）。
 */
public class DemoTwinApplicationGuardTest {

    @Test
    public void testStartRejectsUnsafeProperties() throws Exception {
        Properties unsafe = new Properties();
        unsafe.setProperty("twin.app.port", "0");
        unsafe.setProperty("twin.channel.http_a.url", "http://remote-upstream.invalid:8080/api");
        unsafe.setProperty("twin.scheduler.enabled", "false");
        unsafe.setProperty("twin.discovery.register", "false");

        DemoTwinApplication app = new DemoTwinApplication(unsafe);
        try {
            app.start();
            fail("Expected DemoTwinApplication.start() to throw IllegalStateException for unsafe host");
        } catch (IllegalStateException expected) {
            assertTrue(expected.getMessage().contains("twin.channel.http_a.url"));
        } finally {
            app.stop();
        }
    }

    @Test
    public void testTwinConfigFileSystemPropertyIsLoadedAndEnforcedOnStart() throws Exception {
        File tmp = File.createTempFile("unsafe-twin-", ".properties");
        tmp.deleteOnExit();
        try (OutputStreamWriter writer = new OutputStreamWriter(
                new FileOutputStream(tmp), StandardCharsets.UTF_8)) {
            writer.write("twin.app.port=0\n");
            writer.write("twin.channel.http_b.address=10.20.30.40\n");
            writer.write("twin.scheduler.enabled=false\n");
            writer.write("twin.discovery.register=false\n");
        }

        String prev = System.getProperty("twin.config.file");
        System.setProperty("twin.config.file", tmp.getAbsolutePath());
        DemoTwinApplication app = null;
        try {
            Properties loaded = DemoTwinApplication.loadDefaultProperties();
            app = new DemoTwinApplication(loaded);
            app.start();
            fail("Expected start() to reject unsafe file specified by -Dtwin.config.file");
        } catch (IllegalStateException expected) {
            assertTrue(expected.getMessage().contains("twin.channel.http_b.address"));
        } finally {
            if (app != null) {
                app.stop();
            }
            if (prev == null) {
                System.clearProperty("twin.config.file");
            } else {
                System.setProperty("twin.config.file", prev);
            }
            tmp.delete();
        }
    }

    @Test
    public void testStartRejectsBrokersListWithAnyNonLoopbackItem() throws Exception {
        Properties unsafeBrokers = new Properties();
        unsafeBrokers.setProperty("twin.app.port", "0");
        unsafeBrokers.setProperty(
                "twin.channel.mq.brokers",
                "LOOPBACK:19006,127.0.0.1:19006,remote-broker.invalid:19006"
        );
        unsafeBrokers.setProperty("twin.scheduler.enabled", "false");
        unsafeBrokers.setProperty("twin.discovery.register", "false");

        DemoTwinApplication app = new DemoTwinApplication(unsafeBrokers);
        try {
            app.start();
            fail("Expected start() to reject brokers list containing any non-loopback item");
        } catch (IllegalStateException expected) {
            assertTrue(expected.getMessage().contains("twin.channel.mq.brokers"));
        } finally {
            app.stop();
        }
    }
}
