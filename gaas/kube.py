"""Small kubectl boundary: credentials and raw API errors never enter logs."""
import json
import subprocess


class Kube:
    def __init__(self, context=None):
        # Cluster override flags disable kubectl's implicit in-cluster fallback.
        # The subprocess deadline below bounds calls without changing that config.
        self.prefix = ['kubectl'] + (['--context', context] if context else [])
        self.mutation_guard = None

    def guard(self,kind):
        if kind.lower() not in ('lease','leases') and self.mutation_guard and not self.mutation_guard():
            raise RuntimeError('Controller leadership lost before mutation')

    def call(self, args, value=None):
        try:
            result = subprocess.run(self.prefix + args, input=json.dumps(value) if value is not None else None,
                                    capture_output=True, text=True,timeout=30)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError('Kubernetes request exceeded its deadline; diagnostics withheld') from None
        if result.returncode:
            raise RuntimeError(f'Kubernetes {args[0]} failed (exit {result.returncode}); diagnostics withheld')
        return result.stdout

    def get(self, kind, name, namespace):
        output = self.call(['get', kind, name, '-n', namespace, '--ignore-not-found', '-o', 'json'])
        return json.loads(output) if output.strip() else None

    def listing(self, kind, namespace=None, labels=None):
        args = ['get', kind] + (['-n', namespace] if namespace else ['--all-namespaces'])
        if labels:
            args += ['-l', labels]
        return json.loads(self.call(args + ['-o', 'json']))['items']

    def create(self, value):
        self.guard(value['kind'])
        return json.loads(self.call(['create', '-f', '-', '-o', 'json'], value))

    def replace(self, value):
        self.guard(value['kind'])
        return json.loads(self.call(['replace', '-f', '-', '-o', 'json'], value))

    def patch(self, kind, name, namespace, value, status=False):
        self.guard(kind)
        args = ['patch', kind, name, '-n', namespace, '--type=merge', '-p', json.dumps(value)]
        if status:
            args += ['--subresource=status']
        self.call(args)

    def delete(self, kind, name, namespace):
        self.guard(kind)
        self.call(['delete', kind, name, '-n', namespace, '--ignore-not-found', '--wait=false'])

    def delete_uid(self, obj):
        self.guard(obj['kind'])
        # UID preconditions reject a same-name replacement atomically at the API.
        resources={'v1':{'Service':'services','Secret':'secrets','ConfigMap':'configmaps','PersistentVolumeClaim':'persistentvolumeclaims'},
                   'apps/v1':{'StatefulSet':'statefulsets'},'batch/v1':{'Job':'jobs','CronJob':'cronjobs'}}
        meta=obj['metadata'];version=obj['apiVersion'];resource=resources.get(version,{}).get(obj['kind'])
        if not resource or not meta.get('uid') or not meta.get('namespace'):
            raise ValueError('Bounded namespaced deletion requires an object UID')
        prefix='/api/v1' if version=='v1' else '/apis/'+version
        path=prefix+'/namespaces/'+meta['namespace']+'/'+resource+'/'+meta['name']
        self.call(['delete','--raw',path,'-f','-'],{'apiVersion':'v1','kind':'DeleteOptions','preconditions':{'uid':meta['uid']},'propagationPolicy':'Foreground'})

    def logs(self, name, namespace):
        return self.call(['logs', '-n', namespace, 'job/' + name, '--tail=300'])


def job_state(job):
    for condition in (job or {}).get('status', {}).get('conditions', []):
        if condition.get('status') == 'True':
            if condition['type'] == 'Failed':
                return 'Failed'
            if condition['type'] == 'Complete':
                return 'Complete'
    return 'Pending'


def receipt(output, marker):
    values = [json.loads(line[len(marker):]) for line in output.splitlines() if line.startswith(marker)]
    if len(values) != 1:
        raise ValueError('Successful operation did not return a unique receipt')
    return values[0]
