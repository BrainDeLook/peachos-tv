package com.gathin.tvhome;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

/** Temporary display for a desktop setup session. Does not change any launcher settings. */
public final class InstallProgressActivity extends Activity {
    private static final String ACTION_PROGRESS = "com.gathin.tvhome.PC_INSTALL_PROGRESS";
    private static final String SHELL_PERMISSION = "android.permission.DUMP";
    private static final int ACCENT = 0xffffb69b;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable close = this::finish;
    private final BroadcastReceiver updates = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            display(intent);
        }
    };
    private TextView title;
    private TextView hint;
    private ProgressBar progress;
    private boolean terminal;

    @Override
    protected void onCreate(Bundle savedState) {
        super.onCreate(savedState);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        FrameLayout background = new FrameLayout(this);
        background.setBackground(new GradientDrawable(GradientDrawable.Orientation.TL_BR,
                new int[]{0xff32252a, 0xff151922, 0xff11151e}));
        background.setPadding(dp(20), dp(20), dp(20), dp(20));

        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setGravity(Gravity.CENTER);
        content.setPadding(dp(24), dp(30), dp(24), dp(26));
        GradientDrawable card = new GradientDrawable();
        card.setColor(0x38ffffff);
        card.setCornerRadius(dp(24));
        card.setStroke(dp(1), 0x24ffffff);
        content.setBackground(card);
        int cardWidth = Math.min(dp(490), getResources().getDisplayMetrics().widthPixels - dp(40));
        background.addView(content, new FrameLayout.LayoutParams(
                cardWidth, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.CENTER));

        TextView brand = new TextView(this);
        brand.setText("PeachOS TV");
        brand.setTextSize(18);
        brand.setTextColor(ACCENT);
        content.addView(brand);

        title = new TextView(this);
        title.setTextSize(26);
        title.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        title.setTextColor(Color.WHITE);
        title.setGravity(Gravity.CENTER);
        title.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        LinearLayout.LayoutParams titleLayout = new LinearLayout.LayoutParams(-1, -2);
        titleLayout.topMargin = dp(14);
        content.addView(title, titleLayout);

        progress = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        progress.setProgressTintList(ColorStateList.valueOf(ACCENT));
        progress.setIndeterminateTintList(ColorStateList.valueOf(ACCENT));
        LinearLayout.LayoutParams barLayout = new LinearLayout.LayoutParams(dp(240), dp(6));
        barLayout.topMargin = dp(22);
        content.addView(progress, barLayout);

        hint = new TextView(this);
        hint.setText(R.string.pc_install_hide_hint);
        hint.setTextSize(14);
        hint.setTextColor(0xffd4ccd2);
        hint.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams hintLayout = new LinearLayout.LayoutParams(-1, -2);
        hintLayout.topMargin = dp(16);
        content.addView(hint, hintLayout);
        setContentView(background);
        if (!display(getIntent())) finish();
    }

    // The flag overload only exists on Android 13+; older releases take the SHELL_PERMISSION-restricted call.
    @SuppressLint("UnspecifiedRegisterReceiverFlag")
    @Override
    protected void onStart() {
        super.onStart();
        IntentFilter filter = new IntentFilter(ACTION_PROGRESS);
        if (Build.VERSION.SDK_INT >= 33) {
            registerReceiver(updates, filter, SHELL_PERMISSION, null, Context.RECEIVER_EXPORTED);
        } else {
            registerReceiver(updates, filter, SHELL_PERMISSION, null);
        }
    }

    private boolean display(Intent intent) {
        if (terminal) return false;
        int stage = intent.getIntExtra("stage", 0);
        int total = Math.max(0, intent.getIntExtra("total", 0));
        int done = Math.min(total, Math.max(0, intent.getIntExtra("done", 0)));
        switch (stage) {
            case 1: title.setText(R.string.pc_install_preparing); break;
            case 2: title.setText(getString(R.string.pc_install_cleaning, done, total)); break;
            case 3: title.setText(R.string.pc_install_complete); break;
            case 4: title.setText(R.string.pc_install_interrupted); break;
            default: return false;
        }
        terminal = stage == 3 || stage == 4;
        hint.setVisibility(terminal ? View.GONE : View.VISIBLE);
        progress.setIndeterminate(stage == 1);
        progress.setMax(Math.max(1, total));
        progress.setProgress(stage == 3 ? progress.getMax() : done, true);
        handler.removeCallbacks(close);
        handler.postDelayed(close, terminal ? 3500 : 45_000);
        return true;
    }

    private int dp(int size) {
        return Math.round(size * getResources().getDisplayMetrics().density);
    }

    @Override
    protected void onStop() {
        super.onStop();
        unregisterReceiver(updates);
        finish();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacks(close);
        super.onDestroy();
    }
}
