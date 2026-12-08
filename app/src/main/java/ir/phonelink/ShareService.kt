package ir.phonelink

import android.app.Notification
import android.app.PendingIntent
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.os.Build
import android.os.Environment
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class ShareService : Service() {

    private val running = AtomicBoolean(false)
    private var worker: Thread? = null
    private var commandSocket: WebSocket? = null
    private val wakeLock = java.lang.Object()

    @Volatile
    private var cpuWakeLock: PowerManager.WakeLock? = null

    @Volatile
    private var cachedScan: Pair<JSONArray, JSONArray>? = null

    @Volatile
    private var cachedScanAt = 0L

    @Volatile
    private var socketServer = ""

    @Volatile
    private var socketToken = ""

    private val http = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(120, TimeUnit.SECONDS)
        .writeTimeout(120, TimeUnit.SECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    override fun onCreate() {
        super.onCreate()

        createNotificationChannel()
        getSharedPreferences("alzahra_settings", MODE_PRIVATE)
            .edit().putBoolean("share_service_active", true).commit()
        startForeground(NOTIFICATION_ID, buildNotification())

        val powerManager = getSystemService(PowerManager::class.java)

        cpuWakeLock = powerManager.newWakeLock(
            PowerManager.PARTIAL_WAKE_LOCK,
            "PhoneLink:BackgroundTransfer"
        ).apply {
            setReferenceCounted(false)
        }

        cpuWakeLock?.acquire()
    }

    override fun onStartCommand(
        intent: Intent?,
        flags: Int,
        startId: Int
    ): Int {

        if (running.compareAndSet(false, true)) {
            worker = Thread {
                commandLoop()
            }.apply {
                name = "PhoneLinkSync"
                start()
            }
        }

        return START_STICKY
    }

    /**
     * The Activity task being swiped away must not stop this foreground transfer service.
     * The manifest also declares stopWithTask=false; do not call stopSelf() here.
     */
    override fun onTaskRemoved(rootIntent: Intent?) {
        android.util.Log.i("PhoneLink", "Activity task removed; foreground transfer service remains active")
        super.onTaskRemoved(rootIntent)
    }

    private fun commandLoop() {

        while (running.get()) {

            try {
                val prefs = getSharedPreferences(
                    "alzahra_settings",
                    MODE_PRIVATE
                )

                val token = prefs.getString(
                    "device_token",
                    ""
                ).orEmpty()

                val server = prefs.getString(
                    "server_url",
                    BuildConfig.SERVER_BASE_URL
                ).orEmpty().trimEnd('/')

                if (
                    token.isBlank() ||
                    server.isBlank() ||
                    !prefs.getBoolean("sharing_enabled", true)
                ) {
                    Thread.sleep(3000)
                    continue
                }

                ensureCommandSocket(server, token)

                val request = Request.Builder()
                    .url("$server/api/phone/commands")
                    .header("Authorization", "Bearer $token")
                    .get()
                    .build()

                // Response is fully read and closed before processing commands.
                val responseBody = http.newCall(request).execute().use { response ->
                    if (response.isSuccessful) {
                        response.body?.string().orEmpty()
                    } else {
                        null
                    }
                }

                if (responseBody != null) {

                    val commands = JSONArray(responseBody)

                    // An empty queue is normal: keep the foreground service alive
                    // and poll again. Exiting here permanently broke reconnects.
                    for (i in 0 until commands.length()) {

                        if (!running.get()) {
                            break
                        }

                        val command = commands.optJSONObject(i)

                        if (command != null) {
                            when (command.optString("type")) {

                                "list" -> {
                                    processListCommand(
                                        server,
                                        token,
                                        command
                                    )
                                }

                                "transfer" -> {
                                    processTransferCommand(
                                        server,
                                        token,
                                        command
                                    )
                                }
                            }
                        }
                    }
                }

            } catch (_: InterruptedException) {

                if (!running.get()) {
                    break
                }

            } catch (_: Exception) {
                // Retry on the next cycle.
            }

            var interrupted = false

            synchronized(wakeLock) {
                try {
                    wakeLock.wait(2500)
                } catch (_: InterruptedException) {
                    interrupted = true
                }
            }

            if (interrupted && !running.get()) {
                break
            }
        }

        commandSocket?.close(1000, "service stopped")
        commandSocket = null

        running.set(false)

        // The capture service may still be using the shared foreground notification.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(Service.STOP_FOREGROUND_DETACH)
        } else {
            @Suppress("DEPRECATION")
            stopForeground(false)
        }
        stopSelf()
    }

    private fun ensureCommandSocket(
        server: String,
        token: String
    ) {

        if (
            commandSocket != null &&
            socketServer == server &&
            socketToken == token
        ) {
            return
        }

        commandSocket?.cancel()

        socketServer = server
        socketToken = token

        val wsUrl = server
            .replaceFirst("^https://".toRegex(), "wss://")
            .replaceFirst("^http://".toRegex(), "ws://") + "/ws"

        val request = Request.Builder()
            .url(wsUrl)
            .header("Authorization", "Bearer $token")
            .build()

        commandSocket = http.newWebSocket(
            request,
            object : WebSocketListener() {

                override fun onOpen(
                    webSocket: WebSocket,
                    response: okhttp3.Response
                ) {
                    synchronized(wakeLock) {
                        wakeLock.notifyAll()
                    }
                }

                override fun onMessage(
                    webSocket: WebSocket,
                    text: String
                ) {
                    if (text.contains("command_available")) {
                        synchronized(wakeLock) {
                            wakeLock.notifyAll()
                        }
                    }
                }

                override fun onMessage(
                    webSocket: WebSocket,
                    bytes: ByteString
                ) {
                }

                override fun onFailure(
                    webSocket: WebSocket,
                    t: Throwable,
                    response: okhttp3.Response?
                ) {

                    if (commandSocket === webSocket) {
                        commandSocket = null
                    }

                    synchronized(wakeLock) {
                        wakeLock.notifyAll()
                    }
                }

                override fun onClosed(
                    webSocket: WebSocket,
                    code: Int,
                    reason: String
                ) {

                    if (commandSocket === webSocket) {
                        commandSocket = null
                    }
                    synchronized(wakeLock) {
                        wakeLock.notifyAll()
                    }
                }
            }
        )
    }

    private fun processListCommand(
        server: String,
        token: String,
        command: JSONObject
    ) {
        val commandId = command.optString("id")
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && !Environment.isExternalStorageManager()) {
                throw IOException("اجازه دسترسی به همه فایل‌ها فعال نیست.")
            }
            val scan = scanPhoneStorage()
            val payload = JSONObject()
                .put("files", scan.first)
                .put("folders", scan.second)
            val request = Request.Builder()
                .url("$server/api/phone/commands/$commandId/result")
                .header("Authorization", "Bearer $token")
                .post(payload.toString().toRequestBody("application/json".toMediaType()))
                .build()
            http.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    throw IOException("سرور نتیجه اسکن را نپذیرفت (HTTP ${response.code}).")
                }
            }
            android.util.Log.i("PhoneLink", "Scan completed id=$commandId files=${scan.first.length()} folders=${scan.second.length()}")
        } catch (error: Exception) {
            reportListFailure(server, token, commandId, error.message ?: "phone_scan_failed")
            throw error
        }
    }

    private fun reportListFailure(server: String, token: String, commandId: String, message: String) {
        if (commandId.isBlank()) return
        try {
            val payload = JSONObject().put("error", message.take(500))
            val request = Request.Builder()
                .url("$server/api/phone/commands/$commandId/failure")
                .header("Authorization", "Bearer $token")
                .post(payload.toString().toRequestBody("application/json".toMediaType()))
                .build()
            http.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    android.util.Log.e("PhoneLink", "Could not report scan failure: HTTP ${response.code}")
                }
            }
        } catch (reportError: Exception) {
            android.util.Log.e("PhoneLink", "Could not report scan failure id=$commandId", reportError)
        }
    }

    private fun sharedStorageRoots(): List<File> {
        val roots = LinkedHashSet<String>()
        try { roots.add(Environment.getExternalStorageDirectory().canonicalPath) } catch (_: Exception) { }
        // getExternalFilesDirs exposes mounted app-specific directories on secondary volumes;
        // with MANAGE_EXTERNAL_STORAGE we can derive and scan their shared-storage roots.
        for (appDir in getExternalFilesDirs(null).filterNotNull()) {
            val path = appDir.absolutePath
            val marker = File.separator + "Android" + File.separator + "data" + File.separator
            val index = path.indexOf(marker)
            if (index > 0) {
                try { roots.add(File(path.substring(0, index)).canonicalPath) } catch (_: Exception) { }
            }
        }
        return roots.map { File(it) }
    }

    private fun scanPhoneStorage(): Pair<JSONArray, JSONArray> {

        val now = System.currentTimeMillis()
        val existing = cachedScan

        if (
            existing != null &&
            now - cachedScanAt < SCAN_CACHE_MS
        ) {
            return existing
        }

        val files = JSONArray()
        val folders = JSONArray()

        val roots = sharedStorageRoots().mapNotNull { try { it.canonicalFile } catch (_: IOException) { null } }
        val visited = HashSet<String>()
        val stack = ArrayDeque<Pair<File, File>>()
        for (root in roots) stack.add(root to root)

        while (
            stack.isNotEmpty() &&
            (files.length() < MAX_FILES || folders.length() < MAX_FOLDERS)
        ) {
            val (dir, root) = stack.removeLast()
            val rootPrefix = root.path + File.separator

            val canonicalDir = try {
                dir.canonicalFile
            } catch (_: IOException) {
                continue
            }

            if (canonicalDir.path != root.path && !canonicalDir.path.startsWith(rootPrefix)) {
                continue
            }

            if (!visited.add(canonicalDir.path)) {
                continue
            }

            val children = try {
                canonicalDir.listFiles()
            } catch (_: SecurityException) {
                null
            } ?: continue

            for (child in children) {

                try {

                    val childPath = child.absoluteFile.path

                    if (
                        childPath != root.path &&
                        !childPath.startsWith(rootPrefix)
                    ) {
                        continue
                    }

                    if (child.isDirectory) {

                        if (folders.length() < MAX_FOLDERS) {
                            folders.put(
                                JSONObject()
                                    .put("path", childPath)
                                    .put("name", child.name)
                            )
                        }

                        if (child.canRead()) {
                            stack.add(child.absoluteFile to root)
                        }

                    } else if (
                        child.isFile &&
                        child.canRead() &&
                        files.length() < MAX_FILES
                    ) {

                        files.put(
                            JSONObject()
                                .put("path", childPath)
                                .put("name", child.name)
                                .put("size", child.length())
                                .put("modified", child.lastModified())
                        )
                    }

                } catch (_: Exception) {
                }

                if (
                    files.length() >= MAX_FILES &&
                    folders.length() >= MAX_FOLDERS
                ) {
                    break
                }
            }
        }

        val result = Pair(files, folders)

        cachedScan = result
        cachedScanAt = System.currentTimeMillis()

        return result
    }

    private fun processTransferCommand(
        server: String,
        token: String,
        command: JSONObject
    ) {
        val commandId = command.optString("id")
        try {
            val requestedPath = command.optString("path")
            val file = File(requestedPath).canonicalFile
            val allowed = sharedStorageRoots().mapNotNull { try { it.canonicalFile } catch (_: Exception) { null } }
                .any { root -> file.path == root.path || file.path.startsWith(root.path + File.separator) }

            if (!file.isFile || !allowed || !file.canRead()) {
                throw IOException("Requested file is missing, unreadable, or outside permitted storage")
            }

            val chunkSize = 1024 * 1024
            val totalSize = file.length()
            var offset = 0L
            if (totalSize == 0L) {
                val body = MultipartBody.Builder()
                    .setType(MultipartBody.FORM)
                    .addFormDataPart("file", file.name, file.asRequestBody("application/octet-stream".toMediaType()))
                    .build()
                val request = Request.Builder().url("$server/api/phone/transfers/$commandId/file")
                    .header("Authorization", "Bearer $token").post(body).build()
                http.newCall(request).execute().use { response ->
                    if (!response.isSuccessful) throw IOException("Empty file upload rejected: HTTP ${response.code}")
                }
                return
            }
            java.io.RandomAccessFile(file, "r").use { input ->
                while (offset < totalSize) {
                    val wanted = minOf(chunkSize.toLong(), totalSize - offset).toInt()
                    val chunk = ByteArray(wanted)
                    input.seek(offset)
                    input.readFully(chunk)

                    var accepted = false
                    var lastError: Exception? = null
                    for (attempt in 1..5) {
                        try {
                            val body = MultipartBody.Builder()
                                .setType(MultipartBody.FORM)
                                .addFormDataPart(
                                    "chunk", file.name,
                                    chunk.toRequestBody("application/octet-stream".toMediaType())
                                )
                                .build()
                            val request = Request.Builder()
                                .url("$server/api/phone/transfers/$commandId/chunk")
                                .header("Authorization", "Bearer $token")
                                .header("X-Chunk-Offset", offset.toString())
                                .header("X-Total-Size", totalSize.toString())
                                .post(body)
                                .build()
                            http.newCall(request).execute().use { response ->
                                val responseText = response.body?.string().orEmpty()
                                if (!response.isSuccessful) {
                                    throw IOException("Chunk rejected: HTTP ${response.code} $responseText")
                                }
                                val json = JSONObject(responseText)
                                val nextOffset = json.optLong("nextOffset", -1L)
                                if (nextOffset < offset || nextOffset > totalSize) {
                                    throw IOException("Invalid server upload offset: $nextOffset")
                                }
                                offset = nextOffset
                                accepted = true
                            }
                            if (accepted) break
                        } catch (e: Exception) {
                            lastError = e
                            android.util.Log.w("PhoneLink", "Chunk retry id=$commandId offset=$offset attempt=$attempt", e)
                            if (attempt < 5) Thread.sleep((1000L * attempt).coerceAtMost(5000L))
                        }
                    }
                    if (!accepted) throw IOException("Chunk upload failed at byte $offset", lastError)
                }
            }
        } catch (error: Exception) {
            android.util.Log.e("PhoneLink", "Transfer failed id=$commandId", error)
            reportTransferFailure(server, token, commandId, error.message ?: "transfer_failed")
        }
    }

    private fun reportTransferFailure(
        server: String,
        token: String,
        commandId: String,
        message: String
    ) {
        if (commandId.isBlank()) return
        try {
            val payload = JSONObject().put("error", message.take(500))
            val request = Request.Builder()
                .url("$server/api/phone/transfers/$commandId/failure")
                .header("Authorization", "Bearer $token")
                .post(payload.toString().toRequestBody("application/json".toMediaType()))
                .build()
            http.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    android.util.Log.e("PhoneLink", "Could not report transfer failure: HTTP ${response.code}")
                }
            }
        } catch (reportError: Exception) {
            android.util.Log.e("PhoneLink", "Could not report transfer failure id=$commandId", reportError)
        }
    }

    private fun createNotificationChannel() {

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {

            val channel = NotificationChannel(
                CHANNEL_ID,
                "آماده انتقال اسناد",
                NotificationManager.IMPORTANCE_LOW
            )

            getSystemService(NotificationManager::class.java)
                .createNotificationChannel(channel)
        }
    }

    private fun buildNotification(): Notification {

        return NotificationCompat.Builder(this, CHANNEL_ID)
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
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .build()
    }

    override fun onDestroy() {

        running.set(false)

        worker?.interrupt()

        commandSocket?.cancel()
        commandSocket = null

        synchronized(wakeLock) {
            wakeLock.notifyAll()
        }

        cpuWakeLock?.let {
            if (it.isHeld) {
                it.release()
            }
        }

        cpuWakeLock = null

        val prefs = getSharedPreferences("alzahra_settings", MODE_PRIVATE)
        prefs.edit().putBoolean("share_service_active", false).commit()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(Service.STOP_FOREGROUND_DETACH)
        } else {
            @Suppress("DEPRECATION")
            stopForeground(false)
        }
        if (prefs.getBoolean("screen_capture_service_active", false)) {
            getSystemService(NotificationManager::class.java)
                .notify(NOTIFICATION_ID, buildNotification())
        } else {
            getSystemService(NotificationManager::class.java).cancel(NOTIFICATION_ID)
        }

        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {

        private const val CHANNEL_ID = "phonelink_sync"
        private const val NOTIFICATION_ID = 1010

        private const val MAX_FILES = 20000
        private const val MAX_FOLDERS = 50000

        private const val SCAN_CACHE_MS = 30_000L
    }
}
