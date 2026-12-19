# ClusterFuzzLite build image for the fuzz targets in fuzz/ (issue #468).
# atheris and pyinstaller come preinstalled in the base image, so neither
# is a dependency of taken itself.
FROM gcr.io/oss-fuzz-base/base-builder-python
COPY . $SRC/taken
WORKDIR $SRC/taken
COPY .clusterfuzzlite/build.sh $SRC/
