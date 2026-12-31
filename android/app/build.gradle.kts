import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// The signing key stays out of the repository (SPEC.md §19): updates must be signed with the same key.
val keyProps = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}

android {
    namespace = "au.lachlan.musichunter"
    compileSdk = 35

    defaultConfig {
        applicationId = "au.lachlan.musichunter"
        minSdk = 29
        targetSdk = 34          // 35 forces edge-to-edge, which the pages don't allow for
        versionCode = 32
        versionName = "0.5.10"
        buildConfigField("String", "SERVER", "\"${project.findProperty("server") ?: "https://music.lachlanrush.com"}\"")   // -Pserver=… for a test build (e.g. the Tailscale address)
        buildConfigField("boolean", "WEB_DEBUG", "${project.hasProperty("webDebug")}")
        buildConfigField("String", "START_PATH", "\"${project.findProperty("start") ?: "/"}\"")   // -Pstart=/next: the one-page app beside the old pages
    }
    signingConfigs {
        if (keyProps.isNotEmpty()) create("release") {
            storeFile = file(keyProps.getProperty("storeFile"))
            storePassword = keyProps.getProperty("storePassword")
            keyAlias = keyProps.getProperty("keyAlias")
            keyPassword = keyProps.getProperty("keyPassword")
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = false
            if (keyProps.isNotEmpty()) signingConfig = signingConfigs.getByName("release")
        }
    }
    buildFeatures { buildConfig = true }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

dependencies {
    val media3 = "1.5.1"
    implementation("androidx.media3:media3-exoplayer:$media3")
    implementation("androidx.media3:media3-session:$media3")
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("com.google.guava:guava:33.3.1-android")
}
