package com.demo.legacytwin.common;

import org.junit.Test;

import java.util.Properties;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

public class DemoRecordTest {
    @Test
    public void testLombokAccessorsAndDigest() {
        DemoRecord rec = new DemoRecord("SC-01", "core-tcp", "OK", "hello");
        assertEquals("SC-01", rec.getScenarioId());
        assertEquals(64, DemoRecord.digestHex("hello").length());
        assertEquals("", DemoRecord.digestHex(null));
    }

    @Test
    public void testStartupSwitchesDefaultOffPass() {
        Properties props = new Properties();
        StartupFaultSwitches.checkAll(props);
        assertTrue(true);
    }

    @Test(expected = IllegalStateException.class)
    public void testStartupSwitchCryptoThrows() {
        Properties props = new Properties();
        props.setProperty("fault.crypto.init", "true");
        StartupFaultSwitches.checkAll(props);
    }
}
