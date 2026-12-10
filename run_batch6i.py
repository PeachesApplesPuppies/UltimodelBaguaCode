import os, json, hashlib, lzma, zlib, struct, math
from pathlib import Path

ROOT=Path('/mnt/data/category5')
NAMES=[
'Data compression - Wikipedia.html',
'Information theory - Wikipedia.html',
'Source code - Wikipedia.html',
'Redundancy (information theory) - Wikipedia.html',
'Decompression equipment - Wikipedia.html',
'Information - Wikipedia.html',
'Lossless compression - Wikipedia.html',
'Lossy compression - Wikipedia.html']
KEY=b'the quick brown fox jumps over the lazy dog'
files={n:(ROOT/n).read_bytes() for n in NAMES}
original_total=sum(map(len,files.values()))
sha={n:hashlib.sha256(b).hexdigest() for n,b in files.items()}
payload=b''.join(files[n] for n in NAMES)
header_base={'files':[{'name':n,'size':len(files[n]),'sha256':sha[n]} for n in NAMES]}

def frame(data, extra=None):
    h=dict(header_base)
    if extra: h.update(extra)
    hb=json.dumps(h,separators=(',',':'),sort_keys=True).encode()
    return b'B6I1'+struct.pack('>I',len(hb))+hb+data

def unframe(raw):
    assert raw[:4]==b'B6I1'
    n=struct.unpack('>I',raw[4:8])[0]
    h=json.loads(raw[8:8+n])
    d=raw[8+n:]
    out={}; p=0
    for f in h['files']:
        b=d[p:p+f['size']]; p+=f['size']
        out[f['name']]=b
    assert p==len(d)
    return out,h

def verify(comp, decoder, name):
    restored=decoder(comp)
    ok=all(hashlib.sha256(restored[n]).hexdigest()==sha[n] for n in NAMES)
    return ok

results=[]
def add(name, archive, decoder, details=''):
    ok=verify(archive,decoder,name)
    results.append({'test':name,'archive_bytes':len(archive),'delta_vs_xz_baseline':len(archive)-xz_size,'exact_all_8_sha256':ok,'details':details})
    if not ok: raise RuntimeError(name+' failed verification')

# Baseline: same explicit metadata/framing, ordinary XZ preset 1.
base_frame=frame(payload)
xz=lzma.compress(base_frame,format=lzma.FORMAT_XZ,preset=1)
xz_size=len(xz)
def dec_xz(c): return unframe(lzma.decompress(c,format=lzma.FORMAT_XZ))[0]
assert verify(xz,dec_xz,'baseline')
results.append({'test':'ordinary_xz_preset1','archive_bytes':xz_size,'delta_vs_xz_baseline':0,'exact_all_8_sha256':True,'details':'JSON file table + concatenated bytes, then XZ preset 1.'})

# Key included in compressed metadata; key is decoder context / model seed.
key_frame=frame(payload,{'decoder_key':KEY.decode(),'scheme':'shared_key_context'})
key_xz=lzma.compress(key_frame,format=lzma.FORMAT_XZ,preset=1)
def dec_key_xz(c): return unframe(lzma.decompress(c))[0]
add('key_stored_as_shared_decoder_context',key_xz,dec_key_xz,'Key is explicitly stored in compressed frame; no transform, tests whether key metadata helps.')

# Use the sentence as actual LZMA history: prefix it before the framed payload.
seeded_stream=lzma.compress(KEY+base_frame,format=lzma.FORMAT_XZ,preset=1)
def dec_seeded_stream(c):
    raw=lzma.decompress(c,format=lzma.FORMAT_XZ)
    assert raw.startswith(KEY)
    return unframe(raw[len(KEY):])[0]
add('key_prefixed_as_lzma_history_then_stripped',seeded_stream,dec_seeded_stream,'Key is the initial LZMA history bytes; decoder strips the known key before parsing the frame. Key overhead is included in compressed stream.')

# Periodic XOR with the key, reversible byte mapping.
xored=bytes(v ^ KEY[i%len(KEY)] for i,v in enumerate(payload))
xor_frame=frame(xored,{'decoder_key':KEY.decode(),'scheme':'periodic_xor'})
xor_xz=lzma.compress(xor_frame,format=lzma.FORMAT_XZ,preset=1)
def dec_xor(c):
    f,_=unframe(lzma.decompress(c)); enc=b''.join(f[x] for x in NAMES)
    dec=bytes(v ^ KEY[i%len(KEY)] for i,v in enumerate(enc))
    rr={}; p=0
    for n in NAMES:
        rr[n]=dec[p:p+len(files[n])]; p+=len(files[n])
    return rr
add('periodic_key_xor_then_xz',xor_xz,dec_xor,'XOR each byte with repeating key; inverse XOR reconstructs source.')

# Key-seeded first-order XOR residual: previous original byte, seeded by final key byte.
res=bytearray(len(payload)); prev=KEY[-1]
for i,v in enumerate(payload):
    res[i]=v ^ prev; prev=v
res_frame=frame(bytes(res),{'decoder_key':KEY.decode(),'scheme':'key_seeded_xor_delta'})
res_xz=lzma.compress(res_frame,format=lzma.FORMAT_XZ,preset=1)
def dec_delta(c):
    f,_=unframe(lzma.decompress(c)); raw=b''.join(f[n] for n in NAMES)
    out=bytearray(len(raw)); prev=KEY[-1]
    for i,v in enumerate(raw): out[i]=v^prev; prev=out[i]
    d=bytes(out); p=0; rr={}
    for n in NAMES: rr[n]=d[p:p+len(files[n])]; p+=len(files[n])
    return rr
add('key_seeded_xor_delta_then_xz',res_xz,dec_delta,'Residual[i] = original[i] XOR previous original byte; initial previous byte is final key byte.')

# Key-derived permutation of the byte alphabet, reversible.
order=sorted(range(256),key=lambda b:hashlib.sha256(KEY+bytes([b])).digest())
perm=bytearray(256)
for new,old in enumerate(order): perm[old]=new
inv=bytearray(256)
for old,new in enumerate(perm): inv[new]=old
mapped=bytes(perm[v] for v in payload)
map_frame=frame(mapped,{'decoder_key':KEY.decode(),'scheme':'key_derived_byte_permutation'})
map_xz=lzma.compress(map_frame,format=lzma.FORMAT_XZ,preset=1)
def dec_perm(c):
    f,_=unframe(lzma.decompress(c)); d=b''.join(f[n] for n in NAMES); d=bytes(inv[v] for v in d)
    p=0; rr={}
    for n in NAMES: rr[n]=d[p:p+len(files[n])]; p+=len(files[n])
    return rr
add('key_derived_byte_permutation_then_xz',map_xz,dec_perm,'Bijective 256-symbol substitution derived deterministically from key.')

# zlib raw DEFLATE: compare matched no-dictionary and key dictionary, include key bytes in archive.
def zraw_compress(data,zdict=None):
    if zdict is None: co=zlib.compressobj(level=9,wbits=-15)
    else: co=zlib.compressobj(level=9,wbits=-15,zdict=zdict)
    return co.compress(data)+co.flush()
def zraw_decompress(data,zdict=None):
    if zdict is None: de=zlib.decompressobj(wbits=-15)
    else: de=zlib.decompressobj(wbits=-15,zdict=zdict)
    return de.decompress(data)+de.flush()
zbase_data=frame(payload)
zbase=zraw_compress(zbase_data)
zbase_archive=b'ZB0'+zbase
# decoder
assert unframe(zraw_decompress(zbase_archive[3:]))[0]==files
results.append({'test':'ordinary_deflate_level9_no_dictionary','archive_bytes':len(zbase_archive),'delta_vs_xz_baseline':len(zbase_archive)-xz_size,'exact_all_8_sha256':True,'details':'Matched DEFLATE comparison baseline; archive includes 3-byte method marker.'})
zkey_data=frame(payload,{'scheme':'preset_dictionary','key_id':'quick-brown-fox'})
zkey=zraw_compress(zkey_data,zdict=KEY)
zkey_archive=b'ZBK'+struct.pack('>H',len(KEY))+KEY+zkey

def dec_zkey(c):
    assert c[:3]==b'ZBK'; klen=struct.unpack('>H',c[3:5])[0]; k=c[5:5+klen]
    return unframe(zraw_decompress(c[5+klen:],zdict=k))[0]
add('deflate_with_quick_brown_fox_preset_dictionary',zkey_archive,dec_zkey,'Raw DEFLATE level 9 with key as preset dictionary; dictionary bytes are included in archive.')

# Store a compact report and raw archives for reproducibility.
report={
 'batch':'6I — preformation / shared-key lossless integration',
 'key':KEY.decode(),
 'corpus_bytes':original_total,
 'files':{n:{'bytes':len(files[n]),'sha256':sha[n]} for n in NAMES},
 'framing':'B6I1 + 4-byte big-endian JSON header length + JSON file table (names, sizes, SHA-256) + concatenated file bytes; compressed as specified.',
 'historical_reference_baseline_bytes':537912,
 'matched_local_xz_baseline_bytes':xz_size,
 'results':results,
 'all_tests_exact':all(x['exact_all_8_sha256'] for x in results),
 'caveat':'Historical 537,912-byte baseline used an earlier framing implementation. This run uses a newly specified explicit frame for a reproducible within-run comparison; do not treat its XZ size as a byte-for-byte reproduction of the historical number.'
}
(ROOT/'batch6I').mkdir(exist_ok=True)
for name,data in [('baseline.xz',xz),('key_context.xz',key_xz),('key_seeded_history.xz',seeded_stream),('periodic_xor.xz',xor_xz),('key_delta.xz',res_xz),('byte_permutation.xz',map_xz),('deflate_no_dict.bin',zbase_archive),('deflate_key_dict.bin',zkey_archive)]:
    (ROOT/'batch6I'/name).write_bytes(data)
(ROOT/'batch6I'/'batch6I_results.json').write_text(json.dumps(report,indent=2))
print(json.dumps(report,indent=2))
