#!/usr/bin/env bash
# Build one Russian story locally (e.g. Apple Silicon MPS + MLX Whisper) or on a remote render
# machine and pull the audio back.
# One command per story. The build reads the mode from stories/modes.json and refuses a
# story whose words do not match its mode.
#
# usage: NARRATION_HOST=local narration/build_story.sh STORY [--skip-critique] [--device auto|mps|cpu]
#        NARRATION_HOST=render-machine narration/build_story.sh STORY [--rounds N] [--workers 1|2]
#        narration/build_story.sh STORY [--voice NAME] [--min-part-words N] [--chapters A-B] [--flat]
#
# Set NARRATION_HOST to "local" or the SSH name of your render machine before you run this.
# Set NARRATION_PYTHON when your Python is not the default path.
set -euo pipefail
HOST=${NARRATION_HOST:?Set NARRATION_HOST to "local" or the SSH name of the render machine}
DEST=${NARRATION_DEST:-bedtime-audiobooks}
BASE=${NARRATION_BASE:-"$HOME/$DEST"}
cd "$(dirname "$0")"

story=${1:?usage: build_story.sh STORY [--rounds N]}
shift
has_workers=0
build_args=()
for arg in "$@"; do
  case $arg in
    --workers|--workers=*) has_workers=1; build_args+=("$arg") ;;
    *) build_args+=("$arg") ;;
  esac
done

[ -f "stories/$story.stressed.txt" ] || { echo "no story: stories/$story.stressed.txt"; exit 2; }

mkdir -p builds
rc=0
if [ "$HOST" = "local" ]; then
  mkdir -p "$BASE/stories" "$BASE/music" "$BASE/books-ru" "$BASE/voice"
  cp "stories/$story.stressed.txt" "$BASE/stories/"
  [ -f "stories/$story.txt" ] && cp "stories/$story.txt" "$BASE/stories/"
  cp "stories/modes.json" "$BASE/stories/"
  if [ -d "voice" ]; then
    for vf in voice/*.wav; do
      [ -f "$vf" ] && [ ! -f "$BASE/$vf" ] && cp "$vf" "$BASE/$vf" || true
    done
  fi
  F5_PY="${NARRATION_F5_PYTHON:-$BASE/f5-env/bin/python}"
  [ -x "$F5_PY" ] || { echo "missing F5 python: $F5_PY"; exit 2; }
  for bed_mode in night morning; do
    bed_path="$BASE/music/${bed_mode}-bed.wav"
    if [ ! -f "$bed_path" ]; then
      echo "generating $bed_path..."
      PYTHONPATH=. "$F5_PY" make_music.py "$bed_mode" "$bed_path" --seconds 600
    fi
  done
  PY="${NARRATION_PYTHON:-}"
  if [ -z "$PY" ]; then
    for cand in "$(command -v python3 || true)" "$F5_PY"; do
      if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c "import mlx_whisper" 2>/dev/null; then
        PY="$cand"
        break
      fi
    done
    PY="${PY:-$F5_PY}"
  fi
  if [ "$has_workers" -eq 0 ] && [ "$(uname -s)" = "Darwin" ]; then
    build_args+=(--workers 1)
  fi
  NARRATION_BASE="$BASE" PYTHONPATH=. "$PY" story_build.py "$story" --python "$F5_PY" ${build_args[@]+"${build_args[@]}"} || rc=$?
  for f in "stories/$story.stressed.txt" "stories/$story.txt" "stories/$story.critique.json" "stories/$story.critique.jsonl"; do
    [ -f "$BASE/$f" ] && cp "$BASE/$f" "$f" 2>/dev/null || true
  done
  [ -f "$BASE/books-ru/$story/$story.build.json" ] && cp "$BASE/books-ru/$story/$story.build.json" "builds/$story.build.json" || true
  [ "$rc" -eq 0 ] || { echo "build failed, code $rc; text and logs kept, audio not replaced"; exit "$rc"; }
else
  ./deploy.sh
  if [ -n "${NARRATION_PYTHON:-}" ]; then
    remote_py=$(printf '%q' "$NARRATION_PYTHON")
  else
    remote_py='$HOME/miniforge3/envs/bedtime/bin/python'
  fi
  ssh -n -o BatchMode=yes "$HOST" \
    "cd '$DEST' && PYTHONPATH=. $remote_py story_build.py '$story' ${build_args[*]:-}" || rc=$?

  for f in "stories/$story.stressed.txt" "stories/$story.txt" "stories/$story.critique.json" "stories/$story.critique.jsonl"; do
    scp -q -o BatchMode=yes "$HOST:$DEST/$f" "$f" </dev/null 2>/dev/null || true
  done
  scp -q -o BatchMode=yes "$HOST:$DEST/books-ru/$story/$story.build.json" "builds/$story.build.json" </dev/null 2>/dev/null || true
  [ "$rc" -eq 0 ] || { echo "build failed, code $rc; text and logs pulled, audio not replaced"; exit "$rc"; }
fi

subset=""
prev=""
for arg in ${build_args[@]+"${build_args[@]}"}; do
  [ "$prev" = "--chapters" ] && subset=$arg
  prev=$arg
done
name=$story
[ -n "$subset" ] && name="$story.chapters-$subset"
out="$HOME/Downloads/Russian-Story-$name.m4a"
if [ "$HOST" = "local" ]; then
  cp "$BASE/books-ru/$name.m4a" "$out"
else
  scp -q -o BatchMode=yes "$HOST:$DEST/books-ru/$name.m4a" "$out" </dev/null
fi
echo "built: $out"
head -1 "stories/$story.stressed.txt" | sed 's/^/title: /'
if [ -n "$subset" ]; then
  echo "chapters $subset only: books-ru/$story.m4a is unchanged"
fi
