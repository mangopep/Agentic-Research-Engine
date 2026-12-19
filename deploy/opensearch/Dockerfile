# OpenSearch reduced to what search needs, with the findings of the unused parts removed.
#
# The official image carries 20 plugins (alerting, anomaly detection, machine learning, SQL, ...). Search here
# needs the security plugin (TLS, users, roles) and k-NN (vectors). Embeddings are made outside, by Ollama. The
# other plugins are removed: less code to attack, less memory, and their bundled libraries (BouncyCastle,
# Jetty, an old Guava) leave the image with them. Two libraries inside the security plugin that cannot be
# removed, Guava and snappy-java, are replaced by the patch releases that fix their advisories. Both jars are
# checked against the digests below. The operating system's shadow-utils package (account tools such as
# useradd and passwd, which nothing here runs) has CVE-2026-150246 and no fixed package exists yet, so it is
# removed. The expat library has CVE-2026-141596 and the operating system repository has the fixed package
# (2.11.0-1.amzn2023.0.2) in the newest Amazon Linux release, not yet in the one this image is pinned to, so only that
# package is upgraded from there. Return to the unmodified image when a release has
# fixed libraries.
FROM opensearchproject/opensearch:2.19.9@sha256:a18d1ba5245830372a50c159074e35caefbd9bf8300a3183815a5b6bae181b43

USER 0
RUN rpm -e --nodeps shadow-utils \
    && dnf -y --releasever=latest upgrade expat \
    && dnf clean all && rm -rf /var/cache/dnf

ADD --checksum=sha256:b530942257fb935f8b2cfaa5f8eb5bd59c555fd8e8d01b8ce98912e077ea606c \
    https://repo1.maven.org/maven2/com/google/guava/guava/33.7.2-jre/guava-33.7.2-jre.jar /tmp/guava.jar
ADD --checksum=sha256:35228628442e4b9797681c7cbd3b26594f6da3379159dbd0cb07094ed3aece0d \
    https://repo1.maven.org/maven2/org/xerial/snappy/snappy-java/1.1.10.9/snappy-java-1.1.10.9.jar /tmp/snappy.jar

WORKDIR /usr/share/opensearch/plugins
RUN keep="opensearch-security opensearch-knn" \
    && for dir in */; do \
         name="${dir%/}"; \
         case " $keep " in *" $name "*) ;; *) rm -rf "$name" ;; esac; \
       done \
    && ls \
    && rm opensearch-security/guava-*.jar opensearch-security/snappy-java-*.jar \
    && install -m 0644 /tmp/guava.jar opensearch-security/guava-33.7.2-jre.jar \
    && install -m 0644 /tmp/snappy.jar opensearch-security/snappy-java-1.1.10.9.jar \
    && rm /tmp/guava.jar /tmp/snappy.jar \
    && chown -R opensearch:opensearch /usr/share/opensearch/plugins \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + 2>/dev/null; true

# The server and security settings travel with the image; only secrets (the users file with its hashes, the
# certificates) are mounted when it runs. The files are read-only to the server's own account.
COPY --chown=root:root --chmod=0644 opensearch.yml /usr/share/opensearch/config/opensearch.yml
COPY --chown=root:root --chmod=0644 security/ /usr/share/opensearch/config/opensearch-security/
RUN rm -f /usr/share/opensearch/config/opensearch-security/internal_users.yml \
    && touch /usr/share/opensearch/config/opensearch-security/internal_users.yml

USER 1000:1000
WORKDIR /usr/share/opensearch
