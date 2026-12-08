package ir.phonelink

import android.app.Activity
import android.app.Notification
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
import android.util.DisplayMetrics
import android.view.WindowManager
import androidx.core.app.NotificationCompat
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import java.io.File
import java.io.FileOutputStream
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Consent-based full-screen capture. Android MediaProjection consent is required
 * for every new projection session. Captures are stored locally until upload succeeds.
 */
class ScreenCaptureService : Service() {

    private var projection: MediaProjection? = null
    private var virtualDisplay: VirtualDisplay? = null
    private var imageReader: ImageReader? = null
    private var handlerThread: HandlerThread? = null
    private var handler: Handler? = null
    private val uploadRunning = AtomicBoolean(false)
    private var nextCaptureAt = 0L
    private var stoppedBySystem = false
    private var stopping = false

    private val http = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(90, TimeUnit.SECONDS)
        .writeTimeout(90, TimeUnit.SECONDS)
        .build()

    private val retryUploads = object : Runnable {
        override fun run() {
            // Heartbeat is diagnostic only; it never attempts to recreate a
            // MediaProjection session without fresh Android user consent.
            if (projection != null && !stopping) {
                getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                    .putLong("screen_capture_last_heartbeat", System.currentTimeMillis())
                    .apply()
            }
            uploadPendingCaptures()
            handler?.postDelayed(this, CAPTURE_INTERVAL_MS)
        }
    }

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
            .putBoolean("screen_capture_service_active", true).apply()
        startCaptureForeground()
        handlerThread = HandlerThread("PhoneLinkScreenCapture").apply { start() }
        handler = Handler(handlerThread!!.looper)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.getBooleanExtra(EXTRA_STOP, false) == true) {
            stopCapture()
            return START_NOT_STICKY
        }
        if (projection != null) return START_NOT_STICKY

        val resultCode = intent?.getIntExtra(EXTRA_RESULT_CODE, 0) ?: 0
        val resultData = if (Build.VERSION.SDK_INT >= 33) {
            intent?.getParcelableExtra(EXTRA_RESULT_DATA, Intent::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent?.getParcelableExtra(EXTRA_RESULT_DATA)
        }
        if (resultCode != Activity.RESULT_OK || resultData == null) {
            stopSelf()
            return START_NOT_STICKY
        }

        try {
            val manager = getSystemService(MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
            projection = manager.getMediaProjection(resultCode, resultData)
            beginProjection()
            handler?.post(retryUploads)
        } catch (e: Exception) {
            android.util.Log.e(TAG, "Unable to initialize MediaProjection", e)
            getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putBoolean("screen_capture_enabled", false).apply()
            stopSelf()
        }
        // Projection consent data cannot be reused after Android kills this process.
        return START_NOT_STICKY
    }

    private fun startCaptureForeground() {
        val notification = buildNotification()
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun beginProjection() {
        val wm = getSystemService(WINDOW_SERVICE) as WindowManager
        val metrics = DisplayMetrics()
        @Suppress("DEPRECATION")
        wm.defaultDisplay.getRealMetrics(metrics)
        val width = metrics.widthPixels.coerceAtLeast(1)
        val height = metrics.heightPixels.coerceAtLeast(1)
        val density = metrics.densityDpi

        val reader = ImageReader.newInstance(width, height, PixelFormat.RGBA_8888, 2)
        imageReader = reader
        nextCaptureAt = 0L

        reader.setOnImageAvailableListener({ source ->
            val image = try { source.acquireLatestImage() } catch (_: Exception) { null }
            if (image != null) {
                try {
                    val now = System.currentTimeMillis()
                    if (now >= nextCaptureAt) {
                        nextCaptureAt = now + CAPTURE_INTERVAL_MS
                        captureImage(image)
                    }
                } catch (e: Exception) {
                    android.util.Log.e(TAG, "Screen image processing failed", e)
                } finally {
                    image.close()
                }
            }
        }, handler)

        projection?.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() {
                stoppedBySystem = true
                getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                    .putBoolean("screen_capture_enabled", false)
                    .putLong("screen_capture_last_heartbeat", 0L)
                    .apply()
                android.util.Log.w(TAG, "MediaProjection stopped by Android/system")
                if (!stopping) stopCapture()
            }
        }, handler)

        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
            .putBoolean("screen_capture_enabled", true)
            .putLong("screen_capture_last_heartbeat", System.currentTimeMillis())
            .apply()

        virtualDisplay = projection?.createVirtualDisplay(
            "PhoneLinkScreenCapture",
            width,
            height,
            density,
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
            reader.surface,
            null,
            handler
        )
    }

    private fun captureImage(image: Image) {
        val plane = image.planes.firstOrNull() ?: return
        val buffer = plane.buffer
        val pixelStride = plane.pixelStride
        val rowStride = plane.rowStride
        val rowPadding = rowStride - pixelStride * image.width
        val paddedWidth = image.width + rowPadding / pixelStride

        val fullBitmap = Bitmap.createBitmap(paddedWidth, image.height, Bitmap.Config.ARGB_8888)
        buffer.rewind()
        fullBitmap.copyPixelsFromBuffer(buffer)
        val cropped = if (paddedWidth != image.width) {
            Bitmap.createBitmap(fullBitmap, 0, 0, image.width, image.height).also { fullBitmap.recycle() }
        } else fullBitmap

        val directory = File(filesDir, CAPTURE_DIRECTORY).apply { mkdirs() }
        val stamp = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())
        val file = File(directory, "screen-$stamp-${UUID.randomUUID()}.jpg")
        FileOutputStream(file).use { output -> cropped.compress(Bitmap.CompressFormat.JPEG, JPEG_QUALITY, output) }
        cropped.recycle()
        android.util.Log.i(TAG, "Screen capture saved: ${file.name}")
        uploadPendingCaptures()
    }

    private fun uploadPendingCaptures() {
        if (!uploadRunning.compareAndSet(false, true)) return
        Thread {
            try {
                val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
                val token = prefs.getString("device_token", "").orEmpty()
                val server = prefs.getString("server_url", BuildConfig.SERVER_BASE_URL).orEmpty().trimEnd('/')
                if (token.isBlank() || server.isBlank()) return@Thread

                val directory = File(filesDir, CAPTURE_DIRECTORY)
                val pending = directory.listFiles { f -> f.isFile && f.extension.equals("jpg", true) }
                    ?.sortedBy { it.lastModified() }.orEmpty()

                for (file in pending) {
                    val uploadId = file.nameWithoutExtension
                    val body = MultipartBody.Builder()
                        .setType(MultipartBody.FORM)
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
                            if (!response.isSuccessful) throw IllegalStateException("Upload HTTP ${response.code}")
                            android.util.Log.i(TAG, "Capture uploaded: ${file.name}")
                            file.delete()
                        }
                    } catch (e: Exception) {
                        android.util.Log.w(TAG, "Capture upload deferred: ${file.name}", e)
                        break // Keep this and later images for the next retry.
                    }
                }
            } finally {
                uploadRunning.set(false)
            }
        }.apply { name = "PhoneLinkCaptureUpload"; start() }
    }

    private fun stopCapture() {
        if (stopping) return
        stopping = true
        handler?.removeCallbacks(retryUploads)
        try { virtualDisplay?.release() } catch (_: Exception) { }
        virtualDisplay = null
        try { imageReader?.setOnImageAvailableListener(null, null) } catch (_: Exception) { }
        try { imageReader?.close() } catch (_: Exception) { }
        imageReader = null
        val oldProjection = projection
        projection = null
        if (!stoppedBySystem) {
            stoppedBySystem = true
            try { oldProjection?.stop() } catch (_: Exception) { }
        }
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
            .putBoolean("screen_capture_service_active", false)
            .putBoolean("screen_capture_enabled", false)
            .putLong("screen_capture_last_heartbeat", 0L)
            .apply()
        val shareStillActive = getSharedPreferences(PREFS, MODE_PRIVATE)
            .getBoolean("share_service_active", false)
        stopForeground(if (shareStillActive) STOP_FOREGROUND_DETACH else STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val manager = getSystemService(NotificationManager::class.java)
            // Both foreground services use the same channel so Android shows one notice.
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "آماده انتقال اسناد", NotificationManager.IMPORTANCE_LOW)
            )
            // Clean up the second channel/notification created by older app versions.
            manager.cancel(LEGACY_NOTIFICATION_ID)
            manager.deleteNotificationChannel(LEGACY_CHANNEL_ID)
        }
    }

    private fun buildNotification(): Notification {
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("آماده انتقال اسناد")
            .setContentText("آماده انتقال اسناد")
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .build()
    }

    override fun onDestroy() {
        stopping = true
        handler?.removeCallbacksAndMessages(null)
        try { virtualDisplay?.release() } catch (_: Exception) { }
        try { imageReader?.close() } catch (_: Exception) { }
        try { projection?.stop() } catch (_: Exception) { }
        projection = null
        handlerThread?.quitSafely()
        handlerThread = null
        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
        prefs.edit()
            .putBoolean("screen_capture_enabled", false)
            .putBoolean("screen_capture_service_active", false)
            .putLong("screen_capture_last_heartbeat", 0L)
            .apply()
        val shareStillActive = prefs.getBoolean("share_service_active", false)
        stopForeground(if (shareStillActive) STOP_FOREGROUND_DETACH else STOP_FOREGROUND_REMOVE)
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        const val EXTRA_RESULT_CODE = "screen_capture_result_code"
        const val EXTRA_RESULT_DATA = "screen_capture_result_data"
        const val EXTRA_STOP = "screen_capture_stop"
        private const val TAG = "PhoneLinkCapture"
        private const val PREFS = "alzahra_settings"
        // Deliberately shared with ShareService: one app notification for both services.
        private const val CHANNEL_ID = "phonelink_sync"
        private const val NOTIFICATION_ID = 1010
        private const val LEGACY_CHANNEL_ID = "phonelink_screen_capture"
        private const val LEGACY_NOTIFICATION_ID = 3030
        private const val CAPTURE_INTERVAL_MS = 30_000L
        private const val CAPTURE_DIRECTORY = "screen-captures"
        private const val JPEG_QUALITY = 75
    }
}
