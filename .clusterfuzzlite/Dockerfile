# Obraz budujący harnessy atheris (ClusterFuzzLite). Tylko CI, nie trafia do dodatku.
FROM gcr.io/oss-fuzz-base/base-builder-python
COPY . $SRC/vultron
WORKDIR $SRC/vultron
COPY .clusterfuzzlite/build.sh $SRC/
