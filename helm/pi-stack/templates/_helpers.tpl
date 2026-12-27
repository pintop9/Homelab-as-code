{{/* Common labels */}}
{{- define "pistack.labels" -}}
app.kubernetes.io/part-of: pi-stack
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version | replace "+" "_" }}
{{- end }}

{{/*
Is a role on? dict "root" $ "role" <name>. Non-empty = yes.
vpn is also on with downloader (it can't run without it); remote and watchSync need mediaServer.
*/}}
{{- define "pistack.roleOn" -}}
{{- $r := .root.Values.roles -}}
{{- if eq .role "vpn" -}}
{{- if or $r.vpn $r.downloader }}true{{ end -}}
{{- else if eq .role "remote" -}}
{{- if and $r.remote $r.mediaServer }}true{{ end -}}
{{- else if eq .role "watchSync" -}}
{{- if and $r.watchSync $r.mediaServer }}true{{ end -}}
{{- else -}}
{{- if get $r .role }}true{{ end -}}
{{- end -}}
{{- end }}

{{/* env list: TZ (+ PUID/PGID for linuxserver.io images) + the app's env. dict "root" "app" */}}
{{- define "pistack.env" -}}
{{- $g := .root.Values.global -}}
- name: TZ
  value: {{ $g.timezone | quote }}
{{- if .app.linuxserver }}
- name: PUID
  value: {{ $g.puid | quote }}
- name: PGID
  value: {{ $g.pgid | quote }}
{{- end }}
{{- range $k, $v := .app.env }}
- name: {{ $k }}
  value: {{ $v | quote }}
{{- end }}
{{- end }}

{{/* One container spec (without the leading "- "). dict "root" "name" "app" */}}
{{- define "pistack.container" -}}
{{- $root := .root -}}
{{- $app := .app -}}
{{- $name := .name -}}
name: {{ $name }}
image: {{ $app.image | quote }}
{{- with $app.args }}
args:
{{ toYaml . | indent 2 }}
{{- end }}
env:
{{ include "pistack.env" (dict "root" $root "app" $app) | indent 2 }}
{{- if $app.ports }}
ports:
{{- range $app.ports }}
  - name: {{ .name }}
    containerPort: {{ .port }}
    protocol: {{ .protocol | default "TCP" }}
    {{- if and $root.Values.global.hostPorts (not $app.hostNetwork) }}
    hostPort: {{ .port }}
    {{- end }}
{{- end }}
{{- end }}
{{- if or $app.volumes $app.gpu $app.initScripts }}
volumeMounts:
{{- range $i, $v := $app.volumes }}
  - name: {{ $name }}-vol-{{ $i }}
    mountPath: {{ $v.mountPath }}
    {{- with $v.propagation }}
    mountPropagation: {{ . }}
    {{- end }}
    {{- if $v.readOnly }}
    readOnly: true          # compose: :ro
    {{- end }}
{{- end }}
{{- if $app.gpu }}
  - name: {{ $name }}-dri
    mountPath: /dev/dri
{{- end }}
{{- if $app.initScripts }}
  - name: {{ $name }}-init
    mountPath: /custom-cont-init.d
    readOnly: true
{{- end }}
{{- end }}
{{- if $app.gpu }}
securityContext:
  privileged: true   # /dev/dri for hardware transcoding (or use the Intel GPU device plugin instead)
{{- else if or (not $app.allowPrivilegeEscalation) $app.capDrop }}
securityContext:
  {{- if not $app.allowPrivilegeEscalation }}
  allowPrivilegeEscalation: false   # compose: no-new-privileges
  {{- end }}
  {{- with $app.capDrop }}
  capabilities:
    drop: {{ toJson . }}   # compose: cap_drop
  {{- end }}
{{- end }}
{{- with $app.probe }}
startupProbe:            # compose: start_period, then 3 failed checks 30s apart before unhealthy
{{ include "pistack.probeAction" . | indent 2 }}
  periodSeconds: 10
  timeoutSeconds: 10
  # start_period + 90s, like compose, so a slow first start (Plex, Postgres replay) isn't restarted early
  failureThreshold: {{ div (add (.startSeconds | default 120) 90) 10 }}
livenessProbe:           # compose: interval 30s, retries 3
{{ include "pistack.probeAction" . | indent 2 }}
  periodSeconds: 30
  timeoutSeconds: 10
  failureThreshold: 3
{{- end }}
{{- with $app.resources }}
resources:
{{ toYaml . | indent 2 }}
{{- end }}
{{- end }}

{{/* A probe's action from an app's probe: {path, port} | {tcp: port} | {exec: [...]} */}}
{{- define "pistack.probeAction" -}}
{{- if .exec }}
exec:
  command:
{{ toYaml .exec | indent 4 }}
{{- else if .tcp }}
tcpSocket:
  port: {{ .tcp }}
{{- else }}
httpGet:
  path: {{ .path }}
  port: {{ .port }}
{{- end }}
{{- end }}

{{/* The volumes an app's container mounts. dict "name" "app" */}}
{{- define "pistack.volumes" -}}
{{- $name := .name -}}
{{- range $i, $v := .app.volumes }}
- name: {{ $name }}-vol-{{ $i }}
  hostPath:
    path: {{ $v.hostPath }}
    {{- $t := "DirectoryOrCreate" }}
    {{- if hasKey $v "type" }}{{ $t = $v.type }}{{ end }}
    {{- if $t }}
    type: {{ $t }}
    {{- end }}
{{- end }}
{{- if .app.gpu }}
- name: {{ $name }}-dri
  hostPath:
    path: /dev/dri
{{- end }}
{{- if .app.initScripts }}
- name: {{ $name }}-init
  configMap:
    name: {{ $name }}-init-scripts
    defaultMode: 0755
{{- end }}
{{- end }}

{{/* nodeSelector / tolerations for every pod */}}
{{- define "pistack.placement" -}}
{{- with .Values.global.nodeSelector }}
nodeSelector:
{{ toYaml . | indent 2 }}
{{- end }}
{{- with .Values.global.tolerations }}
tolerations:
{{ toYaml . | indent 2 }}
{{- end }}
{{- end }}

{{/* The gluetun container (sidecar or alone). dict "root" "app" */}}
{{- define "pistack.gluetun" -}}
{{- $root := .root -}}
name: gluetun
image: {{ .app.image | quote }}
securityContext:
  allowPrivilegeEscalation: false   # compose: no-new-privileges
  capabilities:
    add: [NET_ADMIN]
envFrom:
  - secretRef:
      name: {{ $root.Values.vpn.existingSecret }}     # = qbittorrent/vpn.env
env:
  - name: TZ
    value: {{ $root.Values.global.timezone | quote }}
  - name: FIREWALL_INPUT_PORTS
    value: {{ $root.Values.vpn.inputPorts | quote }}
  - name: FIREWALL_OUTBOUND_SUBNETS                    # home network + the cluster's own networks
    value: {{ printf "%s,%s" $root.Values.vpn.lanSubnet $root.Values.vpn.clusterSubnets | quote }}
  {{- range $k, $v := .app.env }}
  - name: {{ $k }}
    value: {{ $v | quote }}
  {{- end }}
startupProbe:
  exec:
    command: [/gluetun-entrypoint, healthcheck]
  periodSeconds: 5
  failureThreshold: 60       # up to 5 minutes to connect
livenessProbe:
  exec:
    command: [/gluetun-entrypoint, healthcheck]
  periodSeconds: 30
  failureThreshold: 4
volumeMounts:
  - name: tun
    mountPath: /dev/net/tun
  - name: gluetun-data
    mountPath: /gluetun
{{- with .app.resources }}
resources:
{{ toYaml . | indent 2 }}
{{- end }}
{{- end }}
