"""O qBittorrent chama este arquivo quando um download termina (Ferramentas › Opções › Downloads ›
"Executar programa externo ao concluir o torrent"):

    "...\\pythonw.exe" "...\\iptv-player\\ao_terminar_download.py" "%F"

O vídeo entra na lista do Pudim (Filmes › Meus filmes) e ganha legenda em português."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from iptvplayer.autoadd import main, say  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) < 2:
        say("chamado sem o caminho do download")
        sys.exit(1)
    try:
        sys.exit(main(sys.argv[1]))
    except Exception as e:  # noqa: BLE001 - sem console: o erro vai para o arquivo de registro
        import traceback
        say("ERRO: " + "".join(traceback.format_exception(e)))
        sys.exit(1)
