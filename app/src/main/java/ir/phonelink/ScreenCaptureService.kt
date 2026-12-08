package ir.phonelink

import android.app.Notification
import android.app.PendingIntent
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.Image
import android.media.ImageReader
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.PowerManager
import android.util.DisplayMetrics
import android.view.WindowManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import java.io.File
import java.io.FileOutputStream
import java.util.UUID
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * User-consented, visible screen capture. Android's MediaProjection consent is required
 * for every new projection session; the OS may revoke it at any time.
 */
class ScreenCaptureService : Service() {
    private var projection: MediaProjection? = null
    private var virtualDisplay: VirtualDisplay? = null
    private var imageReader: ImageReader? = null
    private var workerThread: HandlerThread? = null
    private var worker: Handler? = null
    private var nextCaptureAt = 0L
    private var uploadThread: Thread? = null
    private var captureWakeLock: PowerManager.WakeLock? = null
    private val active = AtomicBoolean(false)
    private val http = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(90, TimeUnit.SECONDS)
        .writeTimeout(90, TimeUnit.SECONDS)
        .build()

    override fun onCreate() {
        super.onCreate()
        createChannel()
        // Do not enter the mediaProjection foreground state here. Android requires
        // a fresh, valid user-consent result for this service type. Starting it in
        // onCreate lets a system recreation (null Intent) fail before validation.
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // A duplicate start while the current, user-authorized projection is alive must
        // not create a second MediaProjection session or replace its consent token.
        if (active.get()) return START_NOT_STICKY

        // Android may recreate a sticky service with a null Intent after process death.
        // MediaProjection consent is session-bound and cannot safely be reconstructed
        // from a null restart. Do not show a false "active" state or attempt covert capture.
        if (intent == null) {
            android.util.Log.w(TAG, "Service recreated without projection consent; waiting for user to authorize a new session")
            getSharedPreferences("alzahra_settings", MODE_PRIVATE)
                .edit().putBoolean("screen_capture_service_active", false).commit()
            stopSelf(startId)
            return START_NOT_STICKY
        }

        val resultCode = intent.getIntExtra(EXTRA_RESULT_CODE, 0)
        val resultData = if (Build.VERSION.SDK_INT >= 33) {
            intent?.getParcelableExtra(EXTRA_RESULT_DATA, Intent::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent?.getParcelableExtra(EXTRA_RESULT_DATA)
        }
        if (resultCode == 0 || resultData == null) {
            getSharedPreferences("alzahra_settings", MODE_PRIVATE).edit()
                .putBoolean("screen_capture_service_active", false)
                .putBoolean("screen_capture_start_pending", false)
                .apply()
            stopSelf(startId)
            return START_NOT_STICKY
        }
        try {
            // The consent result has been validated. Only now promote this service
            // with the mediaProjection type, as required by Android 10+.
            val notification = buildNotification()
            if (Build.VERSION.SDK_INT >= 29) {
                ServiceCompat.startForeground(
                    this,
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
                )
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
            val manager = getSystemService(MediaProjectionManager::class.java)
            projection = manager.getMediaProjection(resultCode, resultData)
            active.set(true)
            getSharedPreferences("alzahra_settings", MODE_PRIVATE).edit()
                .putBoolean("screen_capture_service_active", true)
                .putBoolean("screen_capture_start_pending", false)
                .apply()
            val powerManager = getSystemService(PowerManager::class.java)
            captureWakeLock = powerManager.newWakeLock(
                PowerManager.PARTIAL_WAKE_LOCK,
                "PhoneLink:ScreenCapture"
            ).apply {
                setReferenceCounted(false)
                acquire()
            }
            startProjection()
            startUploadWorker()
        } catch (e: Exception) {
            android.util.Log.e(TAG, "Could not start MediaProjection", e)
            active.set(false)
            getSharedPreferences("alzahra_settings", MODE_PRIVATE).edit()
                .putBoolean("screen_capture_service_active", false)
                .putBoolean("screen_capture_start_pending", false)
                .apply()
            stopSelf(startId)
        }
        // MediaProjection tokens are single-session consent. Do not ask Android to
        // recreate this service with a null Intent after process death.
        return START_NOT_STICKY
    }

    private fun startProjection() {
        val metrics = DisplayMetrics()
        @Suppress("DEPRECATION")
        val wm = getSystemService(WINDOW_SERVICE) as WindowManager
        @Suppress("DEPRECATION")
        wm.defaultDisplay.getRealMetrics(metrics)
        val width = metrics.widthPixels.coerceAtLeast(1)
        val height = metrics.heightPixels.coerceAtLeast(1)
        val density = metrics.densityDpi.coerceAtLeast(1)

        workerThread = HandlerThread("PhoneLinkScreenCapture").also { it.start() }
        worker = Handler(workerThread!!.looper)
        imageReader = ImageReader.newInstance(width, height, PixelFormat.RGBA_8888, 2)
        imageReader?.setOnImageAvailableListener({ reader ->
            var image: Image? = null
            try {
                image = reader.acquireLatestImage()
                val now = System.currentTimeMillis()
                if (image != null && now >= nextCaptureAt) {
                    nextCaptureAt = now + CAPTURE_INTERVAL_MS
                    saveImage(image)
                }
            } catch (e: Exception) {
                android.util.Log.e(TAG, "Screen frame processing failed", e)
            } finally {
                image?.close()
            }
        }, worker)

        projection?.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() {
                android.util.Log.i(TAG, "MediaProjection was revoked by Android/user")
                active.set(false)
                getSharedPreferences("alzahra_settings", MODE_PRIVATE).edit()
                    .putBoolean("screen_capture_service_active", false)
                    .putBoolean("screen_capture_start_pending", false)
                    .apply()
                stopSelf()
            }
        }, worker)

        virtualDisplay = projection?.createVirtualDisplay(
            "PhoneLinkScreenCapture",
            width,
            height,
            density,
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
            imageReader?.surface,
            null,
            worker
        ) ?: throw IllegalStateException("Android did not create the screen capture display")
    }

    private fun saveImage(image: Image) {
        val plane = image.planes[0]
        val buffer = plane.buffer
        val pixelStride = plane.pixelStride
        val rowStride = plane.rowStride
        val rowPadding = rowStride - pixelStride * image.width
        val paddedWidth = image.width + rowPadding / pixelStride
        val bitmap = Bitmap.createBitmap(paddedWidth, image.height, Bitmap.Config.ARGB_8888)
        bitmap.copyPixelsFromBuffer(buffer)
        val cropped = if (paddedWidth != image.width) {
            Bitmap.createBitmap(bitmap, 0, 0, image.width, image.height).also { bitmap.recycle() }
        } else bitmap

        val dir = File(filesDir, "screen-capture-queue").apply { mkdirs() }
        val file = File(dir, "screen_${System.currentTimeMillis()}_${UUID.randomUUID()}.jpg")
        FileOutputStream(file).use { out ->
            cropped.compress(Bitmap.CompressFormat.JPEG, 72, out)
            out.fd.sync()
        }
        cropped.recycle()
        android.util.Log.i(TAG, "Captured screen image: ${file.name}")
    }

    private fun startUploadWorker() {
        if (uploadThread?.isAlive == true) return
        uploadThread = Thread {
            while (active.get()) {
                try {
                    uploadPendingFiles()
                } catch (e: Exception) {
                    android.util.Log.e(TAG, "Screenshot queue upload failed", e)
                }
                try { Thread.sleep(20_000) } catch (_: InterruptedException) { break }
            }
        }.apply { name = "PhoneLinkScreenUpload"; isDaemon = true; start() }
    }

    private fun uploadPendingFiles() {
        val prefs = getSharedPreferences("alzahra_settings", MODE_PRIVATE)
        val token = prefs.getString("device_token", "").orEmpty()
        val server = prefs.getString("server_url", BuildConfig.SERVER_BASE_URL).orEmpty().trimEnd('/')
        if (token.isBlank() || server.isBlank()) return
        val dir = File(filesDir, "screen-capture-queue")
        val files = dir.listFiles()?.filter { it.isFile && it.extension.equals("jpg", true) }
            ?.sortedBy { it.lastModified() } ?: return
        for (file in files) {
            if (!active.get()) return
            val uploadId = file.nameWithoutExtension.replace(Regex("[^a-zA-Z0-9-]"), "-").take(80)
            val body = MultipartBody.Builder().setType(MultipartBody.FORM)
                .addFormDataPart("file", file.name, file.asRequestBody("image/jpeg".toMediaType()))
                .build()
            val request = Request.Builder()
                .url("$server/api/phone/upload")
                .header("Authorization", "Bearer $token")
                .header("X-Upload-Id", uploadId)
                .post(body)
                .build()
            try {
                http.newCall(request).execute().use { response ->
                    if (response.isSuccessful) {
                        file.delete()
                        android.util.Log.i(TAG, "Screenshot uploaded: ${file.name}")
                    } else {
                        android.util.Log.w(TAG, "Screenshot upload HTTP ${response.code}; kept in queue")
                        return
                    }
                }
            } catch (e: Exception) {
                android.util.Log.w(TAG, "Network unavailable; screenshot kept in queue", e)
                return
            }
        }
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val manager = getSystemService(NotificationManager::class.java)
            // Remove the legacy second-notification channel on upgrade.
            manager.deleteNotificationChannel("phonelink_screen_capture")
            val channel = NotificationChannel(
                CHANNEL_ID,
                "آماده انتقال اسناد",
                NotificationManager.IMPORTANCE_LOW
            )
            manager.createNotificationChannel(channel)
        }
    }

    private fun buildNotification(): Notification = NotificationCompat.Builder(this, CHANNEL_ID)
        .setSmallIcon(android.R.drawable.stat_notify_sync)
        .setContentTitle("آماده انتقال اسناد")
        .setContentText("آماده انتقال اسناد")
        .setContentIntent(PendingIntent.getActivity(
            this,
            1010,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        ))
        .setOngoing(true)
        .setOnlyAlertOnce(true)
        .setCategory(NotificationCompat.CATEGORY_SERVICE)
        .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
        .build()

    override fun onTaskRemoved(rootIntent: Intent?) {
        // stopWithTask=false keeps the foreground service alive when the Activity
        // is swiped from Recents. Re-calling startForeground here is unnecessary
        // and can trigger foreground-service restrictions on newer Android builds.
        android.util.Log.i(TAG, "App task removed; keeping the existing foreground session")
        super.onTaskRemoved(rootIntent)
    }

    override fun onDestroy() {
        active.set(false)
        try { virtualDisplay?.release() } catch (_: Exception) {}
        try { imageReader?.close() } catch (_: Exception) {}
        try { projection?.stop() } catch (_: Exception) {}
        workerThread?.quitSafely()
        captureWakeLock?.let { lock ->
            if (lock.isHeld) lock.release()
        }
        captureWakeLock = null

        val prefs = getSharedPreferences("alzahra_settings", MODE_PRIVATE)
        prefs.edit()
            .putBoolean("screen_capture_service_active", false)
            .putBoolean("screen_capture_start_pending", false)
            .commit()
        // Detach rather than remove the shared notification; ShareService may still own it.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(Service.STOP_FOREGROUND_DETACH)
        } else {
            @Suppress("DEPRECATION")
            stopForeground(false)
        }
        if (prefs.getBoolean("share_service_active", false)) {
            getSystemService(NotificationManager::class.java)
                .notify(NOTIFICATION_ID, buildNotification())
        } else {
            getSystemService(NotificationManager::class.java).cancel(NOTIFICATION_ID)
        }
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        const val EXTRA_RESULT_CODE = "screen_result_code"
        const val EXTRA_RESULT_DATA = "screen_result_data"
        private const val TAG = "PhoneLinkScreenCapture"
        private const val CHANNEL_ID = "phonelink_sync"
        private const val NOTIFICATION_ID = 1010
        private const val CAPTURE_INTERVAL_MS = 60_000L
    }
}
