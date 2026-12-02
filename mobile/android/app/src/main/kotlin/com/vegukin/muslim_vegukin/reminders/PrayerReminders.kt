package com.vegukin.muslim_vegukin.reminders

import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.MediaPlayer
import android.net.Uri
import android.os.Build
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import com.vegukin.muslim_vegukin.MainActivity
import com.vegukin.muslim_vegukin.R
import com.vegukin.muslim_vegukin.widget.PrayerWidgets
import org.json.JSONArray

/** Fires the next reminder, and puts the chain back after a restart or clock change. */
class ReminderReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            PrayerReminders.ACTION_FIRE -> PrayerReminders.fire(context)
            else -> PrayerReminders.scheduleNext(context) // boot, update, clock, permission
        }
    }
}

/**
 * Prayer reminders. The app works out a week of them, texts included, in
 * its own language (lib/features/reminders/) and hands them over with
 * [save]; from then on they arrive with the app closed. One alarm is set,
 * for the soonest; when it fires, that reminder is shown and the next alarm
 * set. Each way of arriving (sound, vibration, silent) is its own channel,
 * as Android fixes sound and vibration per channel.
 *
 * Only one reminder shows at a time: a new one takes the place of the one
 * before, and each goes away by itself when its prayer's time ends.
 */
object PrayerReminders {
    const val ACTION_FIRE = "com.vegukin.muslim_vegukin.REMINDER"

    /** Tapping a reminder opens the app on the prayers page. */
    const val ACTION_OPEN_PRAYERS = "com.vegukin.muslim_vegukin.OPEN_PRAYERS"

    private const val PREFS = "vegukin_reminders"
    private const val KEY_LIST = "list"
    private const val KEY_SHOWN = "shown_until"

    /** When the reminder showing now stops being true (its slot's end). */
    private const val KEY_EXPIRES = "showing_until"

    /** The one place on the screen every reminder goes to. */
    private const val TAG = "prayer"
    private const val NOTIFICATION_ID = 1

    /** A late alarm still shows a reminder this old; anything older is dropped. */
    private const val LATE_MS = 30 * 60 * 1000L

    private val VIBRATION = longArrayOf(0, 220, 140, 220)

    private class Entry(
        val id: Int,
        val at: Long,
        val channel: String,
        val title: String,
        val body: String,
        /** The slot's end; 0 in lists saved before the app sent it. */
        val until: Long,
    )

    fun save(context: Context, json: String) {
        prefs(context).edit().putString(KEY_LIST, json).apply()
        scheduleNext(context)
    }

    fun scheduleNext(context: Context) {
        val now = System.currentTimeMillis()
        var shown = prefs(context).getLong(KEY_SHOWN, 0)
        if (shown > now + 1000) {
            // The clock was set back: what was shown is in the future again.
            shown = now
            prefs(context).edit().putLong(KEY_SHOWN, now).apply()
        }
        clearExpired(context, now)
        val next = load(context).filter { it.at > maxOf(now, shown) }.minByOrNull { it.at }
        // Android 7 has no timeout: the alarm also wakes to take the reminder
        // away, if that comes first.
        val expires = prefs(context).getLong(KEY_EXPIRES, 0).takeIf { Build.VERSION.SDK_INT < 26 && it > now }
        val wake = listOfNotNull(next?.at, expires).minOrNull()
        val alarms = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val intent = fireIntent(context)
        if (wake == null) {
            alarms.cancel(intent)
            return
        }
        if (PrayerWidgets.canAlarmExactly(context)) {
            alarms.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, wake, intent)
        } else {
            // Without "Alarms & reminders" Android may run this a few minutes late.
            alarms.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, wake, intent)
        }
    }

    fun fire(context: Context) {
        val now = System.currentTimeMillis()
        val prefs = prefs(context)
        val shown = prefs.getLong(KEY_SHOWN, 0)
        val due = load(context).filter { it.at > shown && it.at <= now + 1000 }
        // After a long sleep several can be due at once: only the latest still
        // means something, and only while its prayer's time lasts.
        due.filter { it.at > now - LATE_MS && (it.until == 0L || it.until > now) }
            .maxByOrNull { it.at }
            ?.let { show(context, it, now) }
        due.maxOfOrNull { it.at }?.let { prefs.edit().putLong(KEY_SHOWN, it).apply() }
        scheduleNext(context)
    }

    fun notificationsAllowed(context: Context): Boolean =
        (context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).areNotificationsEnabled()

    /** Lets the user hear or feel a choice before keeping it. */
    fun preview(context: Context, mode: String) {
        when (mode) {
            "sound" -> MediaPlayer.create(context, R.raw.vegukin_chime)?.apply {
                setOnCompletionListener { it.release() }
                start()
            }
            "vibrate" -> vibrate(context)
        }
    }

    private fun show(context: Context, entry: Entry, now: Long) {
        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channel = when (entry.channel) {
            "sound" -> CHANNEL_SOUND
            "vibrate" -> CHANNEL_VIBRATE
            else -> CHANNEL_SILENT
        }
        val builder = if (Build.VERSION.SDK_INT >= 26) {
            ensureChannels(context, manager)
            Notification.Builder(context, channel)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(context).apply {
                setDefaults(0)
                when (channel) {
                    CHANNEL_SOUND -> {
                        setSound(chime(context))
                        setVibrate(VIBRATION)
                        setPriority(Notification.PRIORITY_HIGH)
                    }
                    CHANNEL_VIBRATE -> {
                        setVibrate(VIBRATION)
                        setPriority(Notification.PRIORITY_HIGH)
                    }
                    else -> setPriority(Notification.PRIORITY_DEFAULT)
                }
            }
        }
        val notification = builder
            .setSmallIcon(R.drawable.ic_stat_prayer)
            .setColor(0xFF047857.toInt())
            .setContentTitle(entry.title)
            .setContentText(entry.body)
            .setCategory(Notification.CATEGORY_REMINDER)
            .setWhen(entry.at)
            .setShowWhen(true)
            .setAutoCancel(true)
            .setContentIntent(openPrayers(context))
        if (Build.VERSION.SDK_INT >= 26 && entry.until > now) {
            // Android takes it away when the next prayer's time begins, even if
            // that prayer has no reminder. Older phones: see clearExpired.
            notification.setTimeoutAfter(entry.until - now)
        }
        clearOld(manager)
        manager.notify(TAG, NOTIFICATION_ID, notification.build())
        prefs(context).edit().putLong(KEY_EXPIRES, entry.until).apply()
    }

    /**
     * Takes the reminder away once its prayer's time is over, for phones
     * without a timeout (Android 7).
     */
    private fun clearExpired(context: Context, now: Long) {
        val prefs = prefs(context)
        val until = prefs.getLong(KEY_EXPIRES, 0)
        if (until == 0L || until > now) return
        (context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).cancel(TAG, NOTIFICATION_ID)
        prefs.edit().remove(KEY_EXPIRES).apply()
    }

    /** Reminders left by versions that gave each one a place of its own. */
    private fun clearOld(manager: NotificationManager) {
        try {
            manager.activeNotifications
                .filter { it.tag != TAG && it.notification.category == Notification.CATEGORY_REMINDER }
                .forEach { manager.cancel(it.tag, it.id) }
        } catch (e: Exception) {
            // Only tidying: never let it stop the reminder.
        }
    }

    private const val CHANNEL_SOUND = "prayer_sound"
    private const val CHANNEL_VIBRATE = "prayer_vibrate"
    private const val CHANNEL_SILENT = "prayer_silent"

    private fun ensureChannels(context: Context, manager: NotificationManager) {
        if (Build.VERSION.SDK_INT < 26) return
        val sound = NotificationChannel(
            CHANNEL_SOUND,
            context.getString(R.string.reminders_channel_sound),
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            setSound(
                chime(context),
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                    .build(),
            )
            enableVibration(true)
            vibrationPattern = VIBRATION
        }
        val vibrate = NotificationChannel(
            CHANNEL_VIBRATE,
            context.getString(R.string.reminders_channel_vibrate),
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            setSound(null, null)
            enableVibration(true)
            vibrationPattern = VIBRATION
        }
        val silent = NotificationChannel(
            CHANNEL_SILENT,
            context.getString(R.string.reminders_channel_silent),
            NotificationManager.IMPORTANCE_DEFAULT,
        ).apply {
            setSound(null, null)
            enableVibration(false)
        }
        manager.createNotificationChannels(listOf(sound, vibrate, silent))
    }

    private fun chime(context: Context): Uri =
        Uri.parse("android.resource://${context.packageName}/${R.raw.vegukin_chime}")

    private fun vibrate(context: Context) {
        val vibrator = if (Build.VERSION.SDK_INT >= 31) {
            (context.getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as VibratorManager).defaultVibrator
        } else {
            @Suppress("DEPRECATION")
            context.getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
        }
        if (Build.VERSION.SDK_INT >= 26) {
            vibrator.vibrate(VibrationEffect.createWaveform(VIBRATION, -1))
        } else {
            @Suppress("DEPRECATION")
            vibrator.vibrate(VIBRATION, -1)
        }
    }

    private fun openPrayers(context: Context): PendingIntent = PendingIntent.getActivity(
        context,
        2,
        Intent(context, MainActivity::class.java).apply {
            action = ACTION_OPEN_PRAYERS
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        },
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    private fun fireIntent(context: Context): PendingIntent = PendingIntent.getBroadcast(
        context,
        0,
        Intent(context, ReminderReceiver::class.java).setAction(ACTION_FIRE),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    private fun prefs(context: Context) = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    private fun load(context: Context): List<Entry> {
        val json = prefs(context).getString(KEY_LIST, null) ?: return emptyList()
        return try {
            val array = JSONArray(json)
            List(array.length()) { i ->
                val o = array.getJSONObject(i)
                Entry(
                    id = o.getInt("id"),
                    at = o.getLong("at"),
                    channel = o.getString("channel"),
                    title = o.getString("title"),
                    body = o.getString("body"),
                    until = o.optLong("until", 0),
                )
            }
        } catch (e: Exception) {
            emptyList()
        }
    }
}
