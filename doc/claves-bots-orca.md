# Una key virtual por bot de Orca (DGX-2093)

Cada bot de Orca (`orca bot list`) pide a LiteLLM con su propia key virtual, alias = el nombre exacto del bot, para
que el panel rotule cada petición por bot. Antes todos compartían `orca-atlantic`, que sigue viva y sin cambios: la
usan los casos de la compañía, los agentes sueltos de Orca y cualquier bot que aún no tenga key propia.

## Camino (el mismo que `orca-atlantic`)

1. **Key**: `/key/generate` con los `models` de `orca-atlantic` y nada más (sin tpm/rpm/presupuesto/metadata, como ella).
   `orca-atlantic` lleva, además de los ids concretos, `claude-*` y los patrones de familia
   `gpt-*-astra`, `gpt-*-sol`, `gpt-*-terra` y `gpt-*-luna` (DGX-2737): una versión nueva de una familia
   servida por el comodín `gpt-*` entra sin tocar la allowlist de la key. No añadir `gpt-image-*` ni
   `gpt-live-*` por patrón de familia.
2. **Valor**: item de 1Password `k8s-pocharlies/orca-bots-litellm`, un campo oculto por bot cuya etiqueta es el alias
   exacto (`pm`, `Supervisor`…). Escribir en 1Password es solo de `security`: este procedimiento lo ejecuta security.
3. **Pod**: ExternalSecret `orca-bots-litellm` de `k8s-orca-pocharlies` (`k8s/credenciales/externalsecret-bots-litellm.yaml`), un `data` por bot, montado en
   el contenedor `orca`; el shim de `claude` toma la del bot por el `name` de su `bot.json` y, si no la hay, la del pod.
4. **Políticas por alias** (sin ellas la key nueva funciona peor que `orca-atlantic`):
   - este repo: `priority_by_alias` (mapa `{default: -5, company: 5}`), `LITELLM_UNCENSORED_ALLOWED_KEYS`,
     `LITELLM_CHATGPT_ALLOWED_KEYS` y `LITELLM_ORCA_MESA_KEYS` (la mesa cuenta en los topes de Orca, SC-7587)
     (contrato `dgx.litellm.virtual-key.orca-bots.v1`);
   - dgx-infra: `claude_accounts` del panel (`company_control.claude_accounts`), la lista del x86 como `orca-atlantic`;
     sin ella, cualquier `claude-*` del bot da «No deployments available».

Un bot nuevo = las cuatro piezas: su alias en las listas de este repo, en la de dgx-infra y en el ExternalSecret, y su
campo en el item (con el paso de abajo, solo para él). Orden de despliegue: políticas (este repo y dgx-infra) → key y
campo → ExternalSecret; al revés, el bot pide con una key sin política.

## Crear y sembrar (security)

Genera las keys con el master y deja el item en una plantilla `op` en un fichero 0600: ningún valor pasa por la
pantalla, el argv ni el transcript. LiteLLM exige alias únicos (`_enforce_unique_key_alias`): un alias que ya exista
da 400 y el bucle para sin escribir la plantilla.

```bash
set -euo pipefail
BOTS="pm plataforma ops Supervisor it security cto comercial messages analista publisher soporte-skirmshop Sauvage designer ux secretaria"
U=https://litellm.lan.e-dani.com
d=$(mktemp -d) && chmod 700 "$d"
kubectl -n litellm get secret litellm-secrets -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 -d > "$d/m"
H="$d/h"; printf 'Authorization: Bearer %s\n' "$(cat "$d/m")" > "$H"   # cabecera en fichero: el master no va en argv
models=$(curl -sf -G "$U/key/list" -H @"$H" --data-urlencode key_alias=orca-atlantic \
  --data-urlencode return_full_object=true | jq -ce '.keys | if length == 1 then .[0].models else error("orca-atlantic: \(length) keys") end')
echo '{"title":"orca-bots-litellm","category":"SECURE_NOTE","fields":[]}' > "$d/item.json"
for b in $BOTS; do
  jq -n --arg a "$b" --argjson m "$models" '{key_alias: $a, models: $m}' |
    curl -sf "$U/key/generate" -H @"$H" -H 'Content-Type: application/json' -d @- > "$d/r" ||
    { echo "fallo en $b (¿alias ya existe?): las anteriores quedan creadas"; exit 1; }
  jq --arg a "$b" --slurpfile r "$d/r" '.fields += [{id: $a, label: $a, type: "CONCEALED", value: $r[0].key}]' \
    "$d/item.json" > "$d/t" && mv "$d/t" "$d/item.json"
  echo "creada: $b"
done
chmod 600 "$d/item.json"; rm -f "$d/m" "$H" "$d/r"
echo "plantilla: $d/item.json"
```

Después, con la herramienta de escritura de security: `op item create --vault k8s-pocharlies --template "$d/item.json"`
y `shred -u "$d/item.json"`. Para un bot nuevo, `BOTS="<bot>"` y su campo se añade al item existente
(`op item edit orca-bots-litellm --vault k8s-pocharlies` con el valor desde fichero, nunca en argv).

Comprobar sin volcar valores: `/key/info` con cada key da `key_alias` = el bot; `op_check_ref
op://k8s-pocharlies/orca-bots-litellm/<bot>` resuelve. Si hay que deshacer: `/key/delete` con `key_aliases`
(las keys de bot no las usa nadie más).
