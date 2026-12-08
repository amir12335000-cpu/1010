package ir.phonelink

import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.MediaRecorder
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
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Consent-based screen video capture. Android MediaProjection consent and its
 * system-visible recording indicator are required. Video is segmented locally
 * so interrupted network uploads can be retried without losing completed clips.
 */
class ScreenCaptureService : Service() {
    private var projection: MediaProjection? = null
    private var virtualDisplay: VirtualDisplay? = null
    private var recorder: MediaRecorder? = null
    private var currentOutput: File? = null
    private var handlerThread: HandlerThread? = null
    private var handler: Handler? = null
    private var videoWidth = 0
    private var videoHeight = 0
    private val uploadRunning = AtomicBoolean(false)
    private var stoppedBySystem = false
    private var stopping = false

    private val http = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(120, TimeUnit.SECONDS)
        .writeTimeout(120, TimeUnit.SECONDS)
        .build()

    private val rotateSegment = object : Runnable {
        override fun run() {
            if (stopping || projection == null) return
            finishCurrentSegment()
            if (!stopping && projection != null) {
                startNewSegment()
                handler?.postDelayed(this, SEGMENT_DURATION_MS)
            }
        }
    }

    private val retryUploads = object : Runnable {
        override fun run() {
            uploadPendingVideos()
            if (!stopping) handler?.postDelayed(this, UPLOAD_RETRY_MS)
        }
    }

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
            .putBoolean("screen_capture_service_active", true).apply()
        startCaptureForeground()
        handlerThread = HandlerThread("PhoneLinkScreenVideo").apply { start() }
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
            projection?.registerCallback(object : MediaProjection.Callback() {
                override fun onStop() {
                    stoppedBySystem = true
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                        .putBoolean("screen_capture_enabled", false)
                        .putBoolean("screen_capture_service_active", false).apply()
                    if (!stopping) stopCapture()
                }
            }, handler)
            prepareVideoSize()
            startNewSegment()
            handler?.postDelayed(rotateSegment, SEGMENT_DURATION_MS)
            handler?.post(retryUploads)
            getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putBoolean("screen_capture_enabled", true).apply()
        } catch (e: Exception) {
            android.util.Log.e(TAG, "Unable to initialize screen video capture", e)
            getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putBoolean("screen_capture_enabled", false).apply()
            stopCapture()
        }
        // MediaProjection tokens cannot be silently reused after process death.
        return START_NOT_STICKY
    }

    private fun prepareVideoSize() {
        val wm = getSystemService(WINDOW_SERVICE) as WindowManager
        val metrics = DisplayMetrics()
        @Suppress("DEPRECATION")
        wm.defaultDisplay.getRealMetrics(metrics)
        val sourceW = metrics.widthPixels.coerceAtLeast(2)
        val sourceH = metrics.heightPixels.coerceAtLeast(2)
        val scale = minOf(1f, MAX_VIDEO_WIDTH.toFloat() / sourceW, MAX_VIDEO_HEIGHT.toFloat() / sourceH)
        videoWidth = ((sourceW * scale).toInt() / 2 * 2).coerceAtLeast(2)
        videoHeight = ((sourceH * scale).toInt() / 2 * 2).coerceAtLeast(2)
    }

    private fun createRecorder(output: File): MediaRecorder {
        @Suppress("DEPRECATION")
        val r = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) MediaRecorder(this) else MediaRecorder()
        r.setVideoSource(MediaRecorder.VideoSource.SURFACE)
        r.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
        r.setOutputFile(output.absolutePath)
        r.setVideoEncoder(MediaRecorder.VideoEncoder.H264)
        r.setVideoSize(videoWidth, videoHeight)
        r.setVideoFrameRate(VIDEO_FRAME_RATE)
        r.setVideoEncodingBitRate(VIDEO_BIT_RATE)
        r.prepare()
        return r
    }

    private fun startNewSegment() {
        if (stopping || projection == null) return
        val directory = File(filesDir, VIDEO_DIRECTORY).apply { mkdirs() }
        // Abandoned .recording files from a hard process kill are never uploaded.
        directory.listFiles { f -> f.isFile && f.name.endsWith(".recording") }
            ?.filter { System.currentTimeMillis() - it.lastModified() > STALE_RECORDING_MS }
            ?.forEach { it.delete() }
        val stamp = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())
        val baseName = "screen-video-$stamp-${UUID.randomUUID()}"
        val output = File(directory, "$baseName.recording")
        var newRecorder: MediaRecorder? = null
        try {
            newRecorder = createRecorder(output)
            val surface = newRecorder.surface
            if (virtualDisplay == null) {
                val density = resources.displayMetrics.densityDpi
                virtualDisplay = projection?.createVirtualDisplay(
                    "PhoneLinkScreenVideo", videoWidth, videoHeight, density,
                    DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                    surface, null, handler
                ) ?: throw IllegalStateException("Virtual display unavailable")
            } else {
                virtualDisplay?.setSurface(surface)
            }
            newRecorder.start()
            recorder = newRecorder
            currentOutput = output
            android.util.Log.i(TAG, "Video segment started: ${output.name}")
        } catch (e: Exception) {
            try { newRecorder?.reset() } catch (_: Exception) { }
            try { newRecorder?.release() } catch (_: Exception) { }
            try { output.delete() } catch (_: Exception) { }
            android.util.Log.e(TAG, "Could not start video segment", e)
            if (!stopping) handler?.postDelayed({
                if (!stopping && projection != null && recorder == null) startNewSegment()
            }, SEGMENT_RETRY_MS)
        }
    }

    private fun finishCurrentSegment() {
        val current = recorder ?: return
        recorder = null
        val output = currentOutput
        currentOutput = null
        val surface = try { current.surface } catch (_: Exception) { null }
        try { current.stop() } catch (e: Exception) {
            android.util.Log.w(TAG, "Discarding incomplete video segment", e)
        } finally {
            try { virtualDisplay?.setSurface(null) } catch (_: Exception) { }
            try { current.reset() } catch (_: Exception) { }
            try { current.release() } catch (_: Exception) { }
            try { surface?.release() } catch (_: Exception) { }
        }
        // Only finalized, non-empty MP4 files enter the durable upload queue.
        if (output != null) {
            if (output.exists() && output.length() >= MIN_VALID_VIDEO_BYTES) {
                val completed = File(output.parentFile, output.name.removeSuffix(".recording") + ".mp4")
                if (!output.renameTo(completed)) {
                    android.util.Log.w(TAG, "Could not finalize video segment: ${output.name}")
                    output.delete()
                }
            } else output.delete()
        }
        uploadPendingVideos()
    }

    private fun uploadPendingVideos() {
        if (!uploadRunning.compareAndSet(false, true)) return
        Thread {
            try {
                val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
                val token = prefs.getString("device_token", "").orEmpty()
                val server = prefs.getString("server_url", BuildConfig.SERVER_BASE_URL).orEmpty().trimEnd('/')
                if (token.isBlank() || server.isBlank()) return@Thread

                val directory = File(filesDir, VIDEO_DIRECTORY)
                val pending = directory.listFiles { f -> f.isFile && f.extension.equals("mp4", true) }
                    ?.sortedBy { it.lastModified() }.orEmpty()
                for (file in pending) {
                    val uploadId = file.nameWithoutExtension
                    val body = MultipartBody.Builder()
                        .setType(MultipartBody.FORM)
                        .addFormDataPart("file", file.name, file.asRequestBody("video/mp4".toMediaType()))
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
                            file.delete()
                            android.util.Log.i(TAG, "Video segment uploaded: ${file.name}")
                        }
                    } catch (e: Exception) {
                        android.util.Log.w(TAG, "Video upload deferred: ${file.name}", e)
                        break
                    }
                }
            } finally {
                uploadRunning.set(false)
            }
        }.apply { name = "PhoneLinkVideoUpload"; start() }
    }

    private fun startCaptureForeground() {
        val notification = buildNotification()
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
        } else startForeground(NOTIFICATION_ID, notification)
    }

    private fun stopCapture() {
        if (stopping) return
        stopping = true
        handler?.removeCallbacks(rotateSegment)
        handler?.removeCallbacks(retryUploads)
        finishCurrentSegment()
        try { virtualDisplay?.release() } catch (_: Exception) { }
        virtualDisplay = null
        val oldProjection = projection
        projection = null
        if (!stoppedBySystem) {
            stoppedBySystem = true
            try { oldProjection?.stop() } catch (_: Exception) { }
        }
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
            .putBoolean("screen_capture_enabled", false)
            .putBoolean("screen_capture_service_active", false).apply()
        val shareStillActive = getSharedPreferences(PREFS, MODE_PRIVATE)
            .getBoolean("share_service_active", false)
        stopForeground(if (shareStillActive) STOP_FOREGROUND_DETACH else STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val manager = getSystemService(NotificationManager::class.java)
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "آماده انتقال اسناد", NotificationManager.IMPORTANCE_LOW)
            )
            manager.cancel(LEGACY_NOTIFICATION_ID)
            manager.deleteNotificationChannel(LEGACY_CHANNEL_ID)
        }
    }

    private fun buildNotification(): Notification = NotificationCompat.Builder(this, CHANNEL_ID)
        .setSmallIcon(android.R.drawable.stat_notify_sync)
        .setContentTitle("آماده انتقال اسناد")
        .setContentText("آماده انتقال اسناد")
        .setOngoing(true)
        .setOnlyAlertOnce(true)
        .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
        .setCategory(NotificationCompat.CATEGORY_SERVICE)
        .build()

    override fun onDestroy() {
        stopping = true
        handler?.removeCallbacksAndMessages(null)
        try { finishCurrentSegment() } catch (_: Exception) { }
        try { virtualDisplay?.release() } catch (_: Exception) { }
        virtualDisplay = null
        try { projection?.stop() } catch (_: Exception) { }
        projection = null
        handlerThread?.quitSafely()
        handlerThread = null
        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
        prefs.edit().putBoolean("screen_capture_enabled", false)
            .putBoolean("screen_capture_service_active", false).apply()
        val shareStillActive = prefs.getBoolean("share_service_active", false)
        stopForeground(if (shareStillActive) STOP_FOREGROUND_DETACH else STOP_FOREGROUND_REMOVE)
        super.onDestroy()
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        // The activity task being dismissed must not be treated as a request to stop
        // an explicitly consented foreground MediaProjection session.
        android.util.Log.w(TAG, "Activity task removed; keeping foreground capture service alive")
        super.onTaskRemoved(rootIntent)
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        const val EXTRA_RESULT_CODE = "screen_capture_result_code"
        const val EXTRA_RESULT_DATA = "screen_capture_result_data"
        const val EXTRA_STOP = "screen_capture_stop"
        private const val TAG = "PhoneLinkCapture"
        private const val PREFS = "alzahra_settings"
        private const val CHANNEL_ID = "phonelink_sync"
        private const val NOTIFICATION_ID = 1010
        private const val LEGACY_CHANNEL_ID = "phonelink_screen_capture"
        private const val LEGACY_NOTIFICATION_ID = 3030
        private const val VIDEO_DIRECTORY = "screen-video-queue"
        private const val SEGMENT_DURATION_MS = 10_000L
        private const val UPLOAD_RETRY_MS = 10_000L
        private const val SEGMENT_RETRY_MS = 2_000L
        private const val MAX_VIDEO_WIDTH = 1280
        private const val MAX_VIDEO_HEIGHT = 720
        private const val VIDEO_FRAME_RATE = 15
        private const val VIDEO_BIT_RATE = 1_500_000
        private const val MIN_VALID_VIDEO_BYTES = 8_192L
        private const val STALE_RECORDING_MS = 24 * 60 * 60 * 1000L
    }
}
