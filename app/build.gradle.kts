plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val configuredServerUrl = (project.findProperty("serverBaseUrl") as String?) ?: System.getenv("SERVER_BASE_URL") ?: ""
val escapedServerUrl = configuredServerUrl.replace("\\", "\\\\").replace("\"", "\\\"")

val releaseSigningReady = listOf("KEYSTORE_PATH", "KEYSTORE_PASSWORD", "KEY_ALIAS", "KEY_PASSWORD")
    .all { !System.getenv(it).isNullOrBlank() }

android {
    namespace = "ir.phonelink"
    compileSdk = 35

    buildFeatures { buildConfig = true }

    defaultConfig {
        applicationId = "ir.phonelink"
        buildConfigField("String", "SERVER_BASE_URL", "\"$escapedServerUrl\"")
        minSdk = 30
        targetSdk = 35
        versionCode = 3
        versionName = "1.2"
    }

    signingConfigs {
        create("release") {
            val ksPath = System.getenv("KEYSTORE_PATH")
            val ksPassword = System.getenv("KEYSTORE_PASSWORD")
            val ksAlias = System.getenv("KEY_ALIAS")
            val ksKeyPassword = System.getenv("KEY_PASSWORD")
            if (!ksPath.isNullOrBlank() && !ksPassword.isNullOrBlank() &&
                !ksAlias.isNullOrBlank() && !ksKeyPassword.isNullOrBlank()) {
                storeFile = file(ksPath)
                storePassword = ksPassword
                keyAlias = ksAlias
                keyPassword = ksKeyPassword
            }
        }
    }

    buildTypes {
        getByName("release") {
            isMinifyEnabled = false
            // Never sign a release update with the debug key: it cannot update
            // existing installations signed with the original private key.
            signingConfig = if (releaseSigningReady) signingConfigs.getByName("release") else null
        }
        getByName("debug") {
            // debug still works for development
        }
    }

    // نام فایل خروجی APK
    base.archivesName.set("AlzahraUniversity")

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("androidx.core:core:1.15.0")
    implementation("me.pushy:sdk:1.0.129")
}
