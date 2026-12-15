FROM idle-code/base:latest
RUN sudo apt-get update && sudo apt-get install -y ffmpeg && sudo rm -rf /var/lib/apt/lists/*
# Android builds and an emulator for testing the phone app (android/)
RUN sudo apt-get update && sudo apt-get install -y openjdk-17-jdk-headless unzip nginx-light && sudo rm -rf /var/lib/apt/lists/*
ENV ANDROID_HOME=/opt/android-sdk ANDROID_SDK_ROOT=/opt/android-sdk
RUN sudo mkdir -p /opt/android-sdk/cmdline-tools && sudo chown -R "$(id -u):$(id -g)" /opt/android-sdk \
 && cd /opt/android-sdk/cmdline-tools && curl -sSLo tools.zip https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip \
 && unzip -q tools.zip && mv cmdline-tools latest && rm tools.zip \
 && (yes | latest/bin/sdkmanager --licenses >/dev/null) \
 && latest/bin/sdkmanager "platform-tools" "platforms;android-35" "build-tools;34.0.0" "build-tools;35.0.0" "emulator" "system-images;android-35;google_apis;x86_64"
