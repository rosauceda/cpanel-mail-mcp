# Correo MCP (extension de Claude Desktop)

Fuente del bundle `.mcpb` que se instala en Claude Desktop. Corre el servidor
en la computadora del usuario, sobre stdio, con la cuenta que captura al
instalar la extension.

- `manifest.json`: nombre, campos de configuracion y lista de herramientas.
- `pyproject.toml`: dependencias que uv instala la primera vez que arranca.
- `src/server.py`: wrapper que valida la configuracion, arranca el servidor y,
  si no carga, explica por que en el log de la extension.
- `icon.png`

El paquete `cpanel_mail_mcp` no se duplica aqui: `build.sh` lo copia de
`../src` al armar el bundle, asi que la extension lleva el mismo codigo que
esta version del repo.

Hasta 0.7.5 la extension se llamaba "Correo DMF" (`cpanel-mail-dmf`). Con otro
identificador, Claude Desktop instala "Correo MCP" como una extension aparte:
quien tenga "Correo DMF" la desinstala despues de instalar "Correo MCP" y
capturar ahi su cuenta.

## Armar

```bash
./mcpb/build.sh
```

Deja `dist/cpanel-mail-mcp-<version>.mcpb`. Antes de armar una version nueva
sube `version` en `manifest.json` y en `pyproject.toml`; el script se niega si
no coinciden.

## Windows: "Windows bloqueo uno de sus componentes"

uv instala dependencias con DLL nativas sin firma (pydantic-core,
cryptography, pywin32). Smart App Control, una politica de App Control for
Business (WDAC) o AppLocker pueden impedir que carguen. Desde 0.7.2 el wrapper
lo detecta (por el codigo de Windows o por el texto del error) y el log
`mcp-server-Correo MCP.log` dice que lo bloqueo y que hacer:

- Smart App Control activado: como apagarlo en Seguridad de Windows.
- Politica de TI: que carpetas tiene que autorizar TI.
- Antivirus: que carpeta excluir.

Hasta 0.7.1 el mismo error salia como "Revisa que tengas conexion a internet",
lo cual no tenia nada que ver.
