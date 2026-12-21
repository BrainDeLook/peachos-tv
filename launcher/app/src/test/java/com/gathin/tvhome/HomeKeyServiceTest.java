package com.gathin.tvhome;

import org.junit.Test;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

public class HomeKeyServiceTest {
    @Test public void searchAllowsResultBurstButDoesNotKeepExtending() {
        HomeKeyService.SearchWindow search = new HomeKeyService.SearchWindow();
        assertFalse(search.accepts(100));
        search.begin(100);
        assertTrue(search.accepts(200));
        assertTrue(search.accepts(1600));
        assertFalse(search.accepts(1700));
        search.begin(2000);
        assertTrue(search.accepts(6999));
        assertFalse(search.accepts(7000));
    }

    @Test public void physicalHomeEndsSearchImmediately() {
        HomeKeyService.SearchWindow search = new HomeKeyService.SearchWindow();
        search.begin(100);
        search.reset();
        assertFalse(search.accepts(101));
    }

    private static final long SOON = 45_000L;

    @Test public void aTapIsAShortPress() {
        assertTrue(HomeKeyService.isShortPress(1_000, 1_120, 400));
    }

    @Test public void holdingPastTheTimeoutIsALongPress() {
        assertFalse(HomeKeyService.isShortPress(1_000, 1_400, 400));
        assertFalse(HomeKeyService.isShortPress(1_000, 3_000, 400));
    }

    @Test public void firstBindOfANewBootProbes() {
        assertTrue(HomeKeyService.firstBindAfterBoot(12, 11, SOON));
        assertTrue(HomeKeyService.firstBindAfterBoot(1, -1, SOON));
    }

    @Test public void aRebindInTheSameBootDoesNot() {
        assertFalse(HomeKeyService.firstBindAfterBoot(12, 12, SOON));
    }

    @Test public void aBindLongAfterBootDoesNot() {
        assertFalse(HomeKeyService.firstBindAfterBoot(12, 11, HomeKeyService.BOOT_WINDOW_MS));
    }

    @Test public void noBootCountMeansNoProbe() {
        assertFalse(HomeKeyService.firstBindAfterBoot(-1, -1, SOON));
    }

    @Test public void installerTargetProbesOnlyOnceAcrossRepeatedApplies() {
        HomeKeyService.InstallerProbe probe = new HomeKeyService.InstallerProbe();
        assertTrue(probe.applied("com.vendor.home"));
        assertFalse(probe.applied("com.vendor.home"));
        assertFalse(probe.applied("com.vendor.home"));
        assertTrue(probe.applied("com.other.home"));
        assertFalse(probe.applied("com.other.home"));
    }

    @Test public void blankOverrideLeavesThemeProbingAloneAndReenableProbesAgain() {
        HomeKeyService.InstallerProbe probe = new HomeKeyService.InstallerProbe();
        assertFalse(probe.applied(""));
        assertTrue(probe.applied("com.vendor.home"));
        assertFalse(probe.applied(""));
        assertFalse(probe.applied(""));
        assertTrue(probe.applied("com.vendor.home"));
    }

    @Test public void aNewBindingProbesEvenIfTheInstallerTargetHasNotChanged() {
        HomeKeyService.InstallerProbe probe = new HomeKeyService.InstallerProbe();
        assertTrue(probe.applied("com.vendor.home"));
        probe.reset();
        assertTrue(probe.applied("com.vendor.home"));
        assertFalse(probe.applied("com.vendor.home"));
    }
}
