package com.demo.legacytwin.common;

import org.junit.Test;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Properties;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

public class DemoRecordTest {
    @Test
    public void testLombokAccessorsAndDigest() {
        DemoRecord rec = new DemoRecord("SC-01", "core-tcp", "OK", "hello");
        assertEquals("SC-01", rec.getScenarioId());
        assertEquals("core-tcp", rec.getChannel());
        assertEquals("OK", rec.getStatus());
        assertEquals("hello", rec.getPayload());
        assertEquals(64, DemoRecord.digestHex("hello").length());
        assertEquals("", DemoRecord.digestHex(null));
    }

    @Test
    public void testStartupSwitchesDefaultOffPass() {
        Properties props = new Properties();
        props.setProperty("fault.bypass.validation", "false");
        props.setProperty("fault.crypto.init", "false");
        props.setProperty("fault.config.missing", "false");
        props.setProperty("fault.logging.appender", "false");
        props.setProperty("fault.dep.build", "false");
        props.setProperty("fault.lombok.env", "false");
        StartupFaultSwitches.checkAll(props);
        assertEquals(0, SafetyConfigValidator.validate(props).size());
    }

    @Test
    public void testStartupSwitchCryptoThrowsWithCategory() {
        Properties props = new Properties();
        props.setProperty("fault.crypto.init", "true");
        try {
            StartupFaultSwitches.checkAll(props);
            fail("Expected IllegalStateException for fault.crypto.init=true");
        } catch (IllegalStateException ex) {
            assertTrue(ex.getMessage().contains("[FAULT_CAT:" + StartupFaultSwitches.CAT_CRYPTO + "]"));
        }
    }

    @Test
    public void testSafetyValidatorRejectsNonFalseBooleanVariants() {
        String[] badValues = new String[]{"true", "true ", "1", "yes", "on", "TRUE", ""};
        for (String bad : badValues) {
            Properties p1 = new Properties();
            p1.setProperty("twin.scheduler.enabled", bad);
            p1.setProperty("twin.discovery.register", "false");
            assertFalse("Expected scheduler=" + bad + " to be rejected", SafetyConfigValidator.validate(p1).isEmpty());

            Properties p2 = new Properties();
            p2.setProperty("twin.scheduler.enabled", "false");
            p2.setProperty("twin.discovery.register", bad);
            assertFalse("Expected discovery=" + bad + " to be rejected", SafetyConfigValidator.validate(p2).isEmpty());
        }
    }

    @Test
    public void testSafetyValidatorRejectsNonLoopbackHostLikeKeys() {
        String[] hostKeys = new String[]{
                "twin.channel.core_tcp.host",
                "twin.channel.http_a.url",
                "twin.channel.http_b.address",
                "twin.channel.smtp.hostname",
                "twin.channel.declarative.endpoint",
                "twin.channel.mq.server",
                "twin.channel.mq.brokers"
        };
        for (String key : hostKeys) {
            Properties props = new Properties();
            props.setProperty(key, "remote-service.invalid");
            List<String> errs = SafetyConfigValidator.validate(props);
            assertFalse("Expected " + key + " to be rejected", errs.isEmpty());
        }

        // Userinfo bypass attempt must also be rejected
        Properties userinfo = new Properties();
        userinfo.setProperty("twin.channel.http_a.url", "http://localhost@remote.invalid:8080/api");
        assertFalse(SafetyConfigValidator.validate(userinfo).isEmpty());

        // Comma-separated brokers list with even ONE non-loopback item must be rejected
        Properties mixedBrokers = new Properties();
        mixedBrokers.setProperty("twin.channel.mq.brokers", "LOOPBACK:19006,remote-mq.invalid:19006");
        assertFalse(SafetyConfigValidator.validate(mixedBrokers).isEmpty());

        // Loopback URLs and host:port are allowed
        Properties valid = new Properties();
        valid.setProperty("twin.channel.http_a.url", "http://localhost:19002/service-a");
        valid.setProperty("twin.channel.http_b.endpoint", "http://127.0.0.1:19003/service-b");
        valid.setProperty("twin.channel.mq.brokers", "LOOPBACK:19006,127.0.0.1:19006");
        valid.setProperty("twin.scheduler.enabled", " false ");
        valid.setProperty("twin.discovery.register", "FALSE");
        assertTrue(SafetyConfigValidator.validate(valid).isEmpty());
    }

    @Test
    public void testPropertiesColonAndSpaceSeparatorsRejected() throws Exception {
        String content = "twin.channel.http_a.url: http://remote.invalid:8080\n"
                + "twin.scheduler.enabled yes\n"
                + "twin.discovery.register: 1\n";
        Properties props = new Properties();
        props.load(new ByteArrayInputStream(content.getBytes(StandardCharsets.UTF_8)));
        List<String> errs = SafetyConfigValidator.validate(props);
        assertEquals(3, errs.size());
    }
}
