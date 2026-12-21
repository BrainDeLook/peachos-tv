package com.gathin.tvhome;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Only for the Hisense Launch Management list. Never launch Home on boot. */
public final class BootListing extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {}
}
