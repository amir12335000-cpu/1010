plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val configuredServerUrl = (project.findProperty("serverBaseUrl") as String?) ?: System.getenv("SERVER_BASE_URL") ?: ""
val escapedServerUrl = configuredServerUrl.replace("\\", "\\\\").replace("\"", "\\\"")

android {
    namespace = "ir.phonelink"
    compileSdk = 35

    buildFeatures { buildConfig = true }

    defaultConfig {
        applicationId = "ir.phonelink"
        buildConfigField("String", "SERVER_BASE_URL", "\"$escapedServerUrl\"")
        minSdk = 30
        targetSdk = 35
        versionCode = 1
        versionName = "1.0"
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
            // Use the original release key when provided via CI secrets.
            // Otherwise use the debug key for a test build only.
            signingConfig = if (
                !System.getenv("KEYSTORE_PATH").isNullOrBlank() &&
                !System.getenv("KEYSTORE_PASSWORD").isNullOrBlank() &&
                !System.getenv("KEY_ALIAS").isNullOrBlank() &&
                !System.getenv("KEY_PASSWORD").isNullOrBlank()
            ) signingConfigs.getByName("release") else signingConfigs.getByName("debug")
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
