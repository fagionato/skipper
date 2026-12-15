# Runbook sintético (fixture congelada)

Fixture sintética mínima; reapontar para references/ na S3.

Em unidade android, use `--allow-ro` e `--allow-rw` com `--env ANDROID_HOME --env ANDROID_SDK_ROOT --env JAVA_HOME --env ANDROID_AVD_HOME --env GRADLE_USER_HOME --env GRADLE_OPTS`. Se o toolchain Android ausente, pare e reporte; só nesta unidade Android e sem segredos. Trate EXDEV, Maven Central e HTTP 429; evita copiar para dentro do destino parcial; semear modules-2 sem journal faria o Gradle descartar o cache.

```bash
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
export ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-$ANDROID_HOME}"
export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home}"
export ANDROID_AVD_HOME="${ANDROID_AVD_HOME:-$HOME/.android/avd}"
# cache isolado da unidade FORA da worktree (irmão), para não sujar o git; nunca ~/.gradle
export GRADLE_USER_HOME="$(dirname "$WT")/.gradle-$(basename "$WT")"
# Maven local dentro do cache liberado (o sandbox nega ~/.m2), em append ao GRADLE_OPTS do autor
export GRADLE_OPTS="-Dmaven.repo.local=\"$GRADLE_USER_HOME/m2\" ${GRADLE_OPTS:-}"
for p in "$ANDROID_HOME" "$JAVA_HOME"; do
  [ -e "$p" ] || { echo "toolchain Android ausente: $p" >&2; exit 1; }
done
# Recuse symlink no cache; o runner também valida antes de conceder escrita.
test ! -L "$GRADLE_USER_HOME" || { echo "cache Gradle symlink: pare e reporte"; exit 1; }
mkdir -p "$GRADLE_USER_HOME"
# Semear o cache isolado com modules-2 e journal-1/file-access.* do cache padrão: sem
# isso cada unidade baixa o mundo do Maven Central do zero e esbarra no HTTP 429.
# O journal vem antes dos módulos e é obrigatório: sem ele o Gradle trata os arquivos
# clonados como não usados e a limpeza apaga o jar semeado, voltando à rede (429).
# Só modules-2 e os dois file-access.* entram (daemon/ e caches/transforms-* ficam de
# fora); os *.lock que a cópia trouxer são removidos do destino logo após copiar, e só
# quando o destino existe (falha de cópia vira aviso, não aborta o lançamento); nunca symlink.
# Parcial de cópia (journal ou modules-2) é removido no ramo de falha: a 2ª tentativa
# não pode herdar cache sem journal nem journal truncado.
# O journal ausente no destino é restaurado mesmo com modules-2 já presente; sem journal no cache padrão, modules-2
# não é semeado (aviso >&2 abaixo) e a unidade segue sem cache semeado. Idempotente:
# o que já está presente no destino não é recopiado.
# cp -c é clonefile APFS (mesmo volume); || { rm -rf …; cp -R …; } cobre volume diferente/FS sem suporte (EXDEV) e o rm -rf evita copiar para dentro do destino parcial.
mkdir -p "$GRADLE_USER_HOME/caches/journal-1"
_journal_ok=0
if [ -f "$HOME/.gradle/caches/journal-1/file-access.bin" ] && [ -f "$HOME/.gradle/caches/journal-1/file-access.properties" ]; then
  _journal_ok=1
  if [ ! -e "$GRADLE_USER_HOME/caches/journal-1/file-access.bin" ]; then
    cp -c "$HOME/.gradle/caches/journal-1/file-access.bin" "$GRADLE_USER_HOME/caches/journal-1/file-access.bin" 2>/dev/null || cp "$HOME/.gradle/caches/journal-1/file-access.bin" "$GRADLE_USER_HOME/caches/journal-1/file-access.bin" || { rm -f "$GRADLE_USER_HOME/caches/journal-1/file-access.bin"; echo "aviso: falha ao copiar journal-1/file-access.bin para o cache isolado; modules-2 não será semeado" >&2; _journal_ok=0; }
  fi
  if [ ! -e "$GRADLE_USER_HOME/caches/journal-1/file-access.properties" ]; then
    cp -c "$HOME/.gradle/caches/journal-1/file-access.properties" "$GRADLE_USER_HOME/caches/journal-1/file-access.properties" 2>/dev/null || cp "$HOME/.gradle/caches/journal-1/file-access.properties" "$GRADLE_USER_HOME/caches/journal-1/file-access.properties" || { rm -f "$GRADLE_USER_HOME/caches/journal-1/file-access.properties"; echo "aviso: falha ao copiar journal-1/file-access.properties para o cache isolado; modules-2 não será semeado" >&2; _journal_ok=0; }
  fi
else
  echo "aviso: journal-1/file-access.bin ou file-access.properties ausente no cache padrão; semear modules-2 sem journal faria o Gradle descartar o cache semeado e voltar ao HTTP 429 — semeadura de modules-2 pulada" >&2
fi
if [ "$_journal_ok" = 1 ] && [ -d "$HOME/.gradle/caches/modules-2" ] && [ ! -e "$GRADLE_USER_HOME/caches/modules-2" ]; then
  cp -c -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2" 2>/dev/null || { rm -rf "$GRADLE_USER_HOME/caches/modules-2"; cp -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2"; } || { rm -rf "$GRADLE_USER_HOME/caches/modules-2"; echo "aviso: falha ao copiar modules-2 para o cache isolado; unidade segue sem cache semeado" >&2; }
  if [ -d "$GRADLE_USER_HOME/caches/modules-2" ]; then
    find "$GRADLE_USER_HOME/caches/modules-2" -name '*.lock' -delete
  fi
elif [ "$_journal_ok" = 1 ] && [ ! -d "$HOME/.gradle/caches/modules-2" ] && [ ! -e "$GRADLE_USER_HOME/caches/modules-2" ]; then
  echo "aviso: cache padrão modules-2 ausente; semeadura de modules-2 pulada" >&2
fi
```

Lançamento: use `--allow-rw "$GRADLE_USER_HOME"` e `--allow-ro "$ANDROID_HOME" --allow-ro "$ANDROID_SDK_ROOT" --allow-ro "$JAVA_HOME"`; nunca libere `$HOME/.gradle`.
