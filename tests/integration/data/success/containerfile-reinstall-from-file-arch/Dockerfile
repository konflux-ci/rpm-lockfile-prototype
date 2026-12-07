FROM registry.access.redhat.com/ubi9/ubi-minimal@sha256:062c52ff973065752b0965787649db2bcf551a6c727a00e95a3eb42cebadbdab

COPY missing-docs /

RUN architecture="$(rpm --eval '%{_arch}')" && \
    if [ "$architecture" = "x86_64" ]; then \
      dnf -y reinstall $(</missing-docs); \
    fi
