# Emit only the fields needed by the operator's selected observation.
def identifier:
  if type == "string" and length > 0 then . else error("missing object identity") end;

def pod_uid($uid; $label):
  if $uid != null and $label != null and $uid != $label then error("conflicting Pod UIDs")
  else ($uid // $label) | identifier end;

def cri_bindings:
  unique | if (map(.sandbox_id) | unique | length) == length then .
           else error("conflicting sandbox bindings") end;

def owners:
  [.ownerReferences[]? | {kind, name, uid}];

def ref($kind; $via):
  select(. != null) | {kind: $kind, via: $via, name: identifier};

def consumer_refs:
  [
    ((.containers[], .initContainers[]?, .ephemeralContainers[]?) |
      (.env[]?.valueFrom | (.configMapKeyRef.name | ref("ConfigMap"; "env")),
                           (.secretKeyRef.name | ref("Secret"; "env"))),
      (.envFrom[]? | (.configMapRef.name | ref("ConfigMap"; "envFrom")),
                     (.secretRef.name | ref("Secret"; "envFrom")))),
    (.volumes[]? |
      (.configMap.name | ref("ConfigMap"; "volumes")), (.secret.secretName | ref("Secret"; "volumes")),
      (.projected.sources[]? | (.configMap.name | ref("ConfigMap"; "projected")),
                               (.secret.name | ref("Secret"; "projected"))))
  ] | unique;

if $view == "consumers" then
  [.items[] | {namespace: (.metadata.namespace | identifier), name: (.metadata.name | identifier),
               uid: (.metadata.uid | identifier), references: (.spec | consumer_refs)}]
elif $view == "api-pods" then
  [.items[] | {uid: (.metadata.uid | identifier), node: .spec.nodeName}] | sort_by(.uid)
elif $view == "nodes" then
  [.items[].metadata.name | identifier] | sort
elif $view == "sandboxes" then
  [.items[] | {sandbox_id: (.id | identifier), uid: pod_uid(.metadata.uid; .labels["io.kubernetes.pod.uid"])}]
  | cri_bindings
elif $view == "containers" then
  $ARGS.named.sandboxes as $files
  | if ($files | length) != 1 or ($files[0] | type) != "array" then error("expected one sandbox inventory") else . end
  | INDEX($files[0][]; .sandbox_id) as $by_sandbox
  | [.containers[] | (.podSandboxId | identifier) as $id
     | {sandbox_id: $id, uid: pod_uid($by_sandbox[$id].uid; .labels["io.kubernetes.pod.uid"])}]
  | cri_bindings
elif $view == "services" then
  [.items[].metadata | {name, uid: (.uid | identifier)}]
elif $view == "slices" then
  [.items[].metadata | {name, service: .labels["kubernetes.io/service-name"], owners: owners}]
elif $view == "descendants" then
  [.items[] | {kind, name: .metadata.name, uid: (.metadata.uid | identifier), owners: (.metadata | owners)}]
else error("unknown evidence view") end
