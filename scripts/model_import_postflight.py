"""Read-only committed-copy evidence; never imports, launches or deletes anything."""
import copy
import hashlib
import re
import stat
import struct
import shlex
import unicodedata

from model_import_device import Budget, Failure
from model_import_live_callbacks import TARGET


def decode_active_selection(raw):
    """Decode the bounded active-selection subset of ModelRecordCodec V1."""
    def require(condition):
        if not condition:raise Failure('invalid bounded active selection')
    require(type(raw) is bytes and len(raw)<=2048 and raw[:6]==b'LDMR\x01\x00')
    pos=6
    def take(n):
        nonlocal pos
        value=raw[pos:pos+n];pos+=n
        require(len(value)==n)
        return value
    def ident():
        value=take(32);require(re.fullmatch(rb'[0-9a-f]{32}',value) is not None)
        return value
    def flag():
        value=take(1);require(value in [b'\x00',b'\x01'])
        return value==b'\x01'
    epoch=ident();pending=flag()
    if pending:ident()
    require(flag());start=pos;model=ident()
    size=struct.unpack('>q',take(8))[0];length=struct.unpack('>H',take(2))[0]
    require(size>=24 and 1<=length<=1024)
    name=take(length)
    try:text=name.decode('utf-8')
    except UnicodeError:raise Failure('invalid bounded active selection') from None
    require(pos==len(raw) and 1<=len(text)<=256 and text==text.strip()
            and all(unicodedata.category(c) not in ['Cc','Cf','Cs','Zl','Zp'] for c in text))
    digest=lambda data:hashlib.sha256(data).hexdigest()
    return dict(epoch_sha256=digest(epoch),active_sha256=digest(raw[start:]),name_sha256=digest(name),
                size=size,pending=pending,payload_name_sha256=digest(b'model-'+model+b'.gguf'),
                candidate_name_sha256=digest(b'candidate-'+model+b'.part'))


def _require(condition, reason):
    if not condition:raise Failure('unproven committed-copy metadata: '+reason)


def _digest(value):
    return isinstance(value,str) and re.fullmatch('[0-9a-f]{64}',value) is not None


def _root(store):
    parent=store['parent_identity'];model=store['models']
    for node in [parent,model]:
        _require(type(node['mode']) is int and stat.S_ISDIR(node['mode']), 'root mode')
        _require(type(node['inode']) is int and 0<node['inode']<2**63, 'root inode')
    _require(type(model['links']) is int and model['links']>=2, 'models links')
    return dict(parent_identity={k:parent[k] for k in ['mode','inode']},
                models={k:model[k] for k in ['mode','inode','links']})


def _selected(store):
    entries=store['entries']
    _require(isinstance(entries,list) and len(entries)==2, 'store entries count')
    _require(sorted([e['kind'] for e in entries])==['payload','record'], 'store kinds')
    for e in entries:
        _require(all(type(e[k]) is int and 0<=e[k]<2**63 for k in ['mode','links','inode','bytes','mtime']), 'entry ints')
        _require(stat.S_ISREG(e['mode']) and e['links']==1 and e['inode']>0 and _digest(e['name_sha256']), 'entry shape')
    rec=next(e for e in entries if e['kind']=='record');payload=next(e for e in entries if e['kind']=='payload')
    _require(rec['record']=='selection' and rec['name_sha256']==hashlib.sha256(b'selection').hexdigest(), 'record kind')
    _require(0<rec['bytes']<=2048 and _digest(rec['sha256']) and payload['bytes']>=24, 'record/payload size')
    return rec,payload


def verify_committed(expected, observed):
    """Validate final metadata against a prior selection and captured candidate.

    This accepts evidence only; it grants no source cleanup or other mutations.
    The expected baseline/candidate must come from the separately scoped copy.
    """
    try:
        old=expected['before_active'];before=expected['before_store'];store=observed['store']
        old_record,old_payload=_selected(before);rec,payload=_selected(store)
        _require(_root(before)==_root(store) and before['legacy']==store['legacy'], 'root/legacy unchanged')
        _require(old['payload']==old_payload and old['size']==old_payload['bytes'] and old['pending'] is False, 'old before-active')
        _require(all(_digest(old[k]) for k in ['epoch_sha256','active_sha256','name_sha256']), 'old digests')
        raw=observed['record_bytes'];active=decode_active_selection(raw)
        _require(rec['bytes']==len(raw) and rec['sha256']==hashlib.sha256(raw).hexdigest(), 'record bytes/hash')
        source=expected['source'];candidate=expected['candidate']
        _require(type(source['size']) is int and 65<=source['size']<2**63, 'source size')
        _require(all(_digest(source[k]) for k in ['name_sha256','prefix_sha256']), 'source digests')
        _require(type(candidate['inode']) is int and 0<candidate['inode']<2**63, 'candidate inode')
        _require(all(_digest(candidate[k]) for k in ['name_sha256','prefix_sha256']), 'candidate digests')
        _require(active['pending'] is False and active['epoch_sha256']==old['epoch_sha256'], 'active pending/epoch')
        _require(active['active_sha256']!=old['active_sha256'] and rec['sha256']!=old_record['sha256'], 'active and record changed')
        _require(active['size']==source['size']==payload['bytes'] and active['name_sha256']==source['name_sha256'], 'size/name match source')
        _require(active['payload_name_sha256']==payload['name_sha256']!=old_payload['name_sha256'], 'payload name')
        _require(active['candidate_name_sha256']==candidate['name_sha256'], 'candidate name')
        _require(payload['inode']==candidate['inode']!=old_payload['inode'], 'payload inode')
        prefix=observed['payload_prefix']
        _require(type(prefix) is bytes and len(prefix)==64, 'prefix bytes')
        _require(hashlib.sha256(prefix).hexdigest()==source['prefix_sha256']==candidate['prefix_sha256'], 'prefix sha')
        for process in [expected['process'],observed['process']]:
            _require(set(process)=={'pid','uid','start_ticks'}, 'process shape')
            _require(all(type(v) is int and 0<v<2**63 for v in process.values()), 'process ints')
        _require(observed['process']==expected['process'], 'process identity')
        for identity in [expected['identity'],observed['identity']]:
            _require(set(identity)=={'io.github.greprohan.llamadroid'}, 'identity keys')
            apk=identity['io.github.greprohan.llamadroid']
            _require(type(apk['uid']) is int and apk['uid']==expected['process']['uid'], 'apk uid')
            _require(type(apk['bytes']) is int and 0<apk['bytes']<2**63 and _digest(apk['sha256']), 'apk bytes/digest')
        _require(observed['identity']==expected['identity'], 'identity mismatch')
        ui=observed['ui']
        _require(ui['target_focused'] is True and ui['keyguard'] is False and ui['phase'] in ['READY','IMPORTED'], 'UI phase')
        _require(ui['replace_enabled'] is True and all(ui[k] is False for k in ['pending_visible','cancel_visible','reset_visible']), 'UI controls')
        _require(type(ui['active_size']) is int and ui['active_size']==source['size'] and ui['active_name_sha256']==source['name_sha256'], 'UI size/name')
        return dict(status='COMMITTED_COPY_METADATA_VERIFIED',active=dict(active,payload=copy.deepcopy(payload)),
                    same_candidate_promoted=True,single_selected_payload_no_store_debt=True,
                    body_integrity_proven=False,inflight_progress_or_heap_proven=False,external_source_cleanup_verified=False)
    except (KeyError,TypeError,ValueError,AttributeError,StopIteration):
        raise Failure('incomplete committed-copy evidence') from None


def postflight_ui(report, nodes, phase):
    """Normalize current English size text and redacted visible control metadata."""
    try:
        _require(len(nodes)<=4096, 'node limit')
        sizes=[n.get('text','') for n in nodes if n.get('resource-id')==TARGET+':id/active_model_size']
        _require(len(sizes)==1, 'active size text')
        match=re.fullmatch(r'([0-9]{1,19}) bytes',sizes[0]);_require(match is not None, 'active size format')
        size=int(match[1]);_require(24<=size<2**63, 'active size bounds')
        c=report['controls'];name=c['active_model_name']['text_sha256'];_require(_digest(name), 'active name digest')
        return dict(target_focused=report['target_focused'],keyguard=report['keyguard_indicators'],phase=phase,
                    replace_enabled=c['import_button']['enabled']=='true',pending_visible='import_pending' in c,
                    cancel_visible='import_cancel' in c,reset_visible='import_reset' in c,
                    active_name_sha256=name,active_size=size)
    except (KeyError,TypeError,AttributeError):raise Failure('incomplete committed UI observation') from None


def read_committed(callbacks, expected, read_identity, read_ui, deadline, *, observer_exit):
    """Read final evidence only after verified observer termination; no mutations."""
    try:
        _require(type(observer_exit) is int and observer_exit==124, 'observer teardown exit')
        bound=callbacks.expected;_require(bound is not None, 'expected binding')
        _require(callable(read_identity) and callable(read_ui), 'postflight readers')
        old_record,old_payload=_selected(expected['before_store'])
        _require(callbacks.baseline==expected['before_store'] and callbacks.process==expected['process'], 'callbacks binding')
        _require(bound['root_identity']==_root(expected['before_store']) and bound['payload']==old_payload, 'expected root/payload')
        _require(bound['process']==expected['process'] and bound['record_sha256']==old_record['sha256'], 'expected process/record')
        _require(bound['candidate']==expected['candidate'] and callbacks.prefix==expected['source']['prefix_sha256'], 'expected candidate/prefix')
        _require(callbacks.total==expected['source']['size'], 'expected total')
        def capture():
            d=callbacks.device;process=callbacks._epoch();first=callbacks.inventory(d)
            _require(callbacks.clock()<deadline, 'deadline')
            rec,_=_selected(first)
            raw=d.call(['exec-out','run-as',TARGET,'head','-c','2049','no_backup/models/selection'],Budget(10),limit=2049)
            active=decode_active_selection(raw)
            _require(rec['bytes']==len(raw) and rec['sha256']==hashlib.sha256(raw).hexdigest(), 'record bytes/hash')
            script='find no_backup/models -mindepth 1 -maxdepth 1 -type f -name "model-*.gguf"'
            paths=d.call(['shell','run-as '+TARGET+' sh -c '+shlex.quote(script)],Budget(5),limit=8192).splitlines()
            _require(len(paths)==1 and re.fullmatch(rb'no_backup/models/model-[0-9a-f]{32}\.gguf',paths[0]) is not None, 'payload path')
            _require(hashlib.sha256(paths[0].rsplit(b'/',1)[-1]).hexdigest()==active['payload_name_sha256'], 'payload name hash')
            prefix=d.call(['exec-out','run-as',TARGET,'head','-c','64',paths[0].decode('ascii')],Budget(5),limit=64)
            identity=read_identity(d);_require(callbacks.clock()<deadline, 'deadline')
            ui=read_ui(d);_require(callbacks.clock()<deadline, 'deadline')
            second=callbacks.inventory(d);_require(callbacks.clock()<deadline, 'deadline')
            _require(first==second and callbacks._epoch()==process, 'store stability')
            return verify_committed(expected,dict(store=second,record_bytes=raw,payload_prefix=prefix,
                                    process=process,identity=identity,ui=ui))
        return callbacks._bound(deadline,capture)
    except Failure:
        raise
    except Exception:
        raise Failure('committed postflight callback failed; details suppressed') from None
