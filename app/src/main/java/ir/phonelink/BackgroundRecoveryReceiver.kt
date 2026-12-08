package ir.phonelink

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Environment
import android.util.Log

/** Restarts only the ordinary transfer service after a device reboot or app update.
 * MediaProjection is deliberately NOT restarted here: Android requires fresh user consent.
 */
class BackgroundRecoveryReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        if (action != Intent.ACTION_BOOT_COMPLETED && action != Intent.ACTION_MY_PACKAGE_REPLACED) return

        val prefs = context.getSharedPreferences("alzahra_settings", Context.MODE_PRIVATE)
        if (prefs.getString("device_token", null).isNullOrBlank()) return
        if (!prefs.getBoolean("sharing_enabled", true)) return
        if (Build.VERSION.SDK_INT >= 30 && !Environment.isExternalStorageManager()) return
        if (Build.VERSION.SDK_INT >= 33 &&
            context.checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return

        try {
            val service = Intent(context, ShareService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) context.startForegroundService(service)
            else context.startService(service)
            Log.i("PhoneLinkRecovery", "Transfer service restart requested after $action")
        } catch (e: Exception) {
            Log.e("PhoneLinkRecovery", "Could not restart transfer service after $action", e)
        }
    }
}
