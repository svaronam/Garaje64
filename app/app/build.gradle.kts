plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "es.svaronam.garaje64"
    compileSdk = 35

    defaultConfig {
        applicationId = "es.svaronam.garaje64"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "0.1.0"
    }

    // Firma fija para que cada APK nueva se instale encima de la anterior
    signingConfigs {
        create("propia") {
            storeFile = file("garaje64.keystore")
            storePassword = "garaje64"
            keyAlias = "garaje64"
            keyPassword = "garaje64"
        }
    }

    buildTypes {
        getByName("debug") { signingConfig = signingConfigs.getByName("propia") }
        getByName("release") {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("propia")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.activity:activity-ktx:1.9.3")
}
