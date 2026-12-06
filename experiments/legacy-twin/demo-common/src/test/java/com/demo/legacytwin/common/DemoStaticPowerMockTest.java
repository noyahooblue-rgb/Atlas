package com.demo.legacytwin.common;

import org.junit.Test;
import org.junit.runner.RunWith;
import org.powermock.api.mockito.PowerMockito;
import org.powermock.core.classloader.annotations.PrepareForTest;
import org.powermock.modules.junit4.PowerMockRunner;

import static org.junit.Assert.assertEquals;

/**
 * 复刻老系统 PowerMock 1.6.6 静态方法打桩测试类（供 PIT 排除绕法在 CI 中实测验证）。
 */
@RunWith(PowerMockRunner.class)
@PrepareForTest(DemoRecord.class)
public class DemoStaticPowerMockTest {
    @Test
    public void testMockStaticDigest() {
        PowerMockito.mockStatic(DemoRecord.class);
        PowerMockito.when(DemoRecord.digestHex("synthetic")).thenReturn("mocked-digest");
        assertEquals("mocked-digest", DemoRecord.digestHex("synthetic"));
    }
}
