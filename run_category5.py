from pathlib import Path
import os, re, json, hashlib, lzma, zlib, bz2, struct, math, collections, statistics

ROOT=Path('/mnt/data/category5')
files=sorted(ROOT.glob('*.html'))
assert len(files)==8, [p.name for p in files]
blobs=[p.read_bytes() for p in files]
names=[p.name for p in files]
orig=sum(map(len,blobs))

def pack_parts(parts, names=names):
    # deterministic framing: magic, count, then UTF-8 name length/name and byte length/payload
    out=bytearray(b'KAKUNA5\0')+struct.pack('>I',len(parts))
    for n,b in zip(names,parts):
        nb=n.encode(); out+=struct.pack('>H',len(nb))+nb+struct.pack('>Q',len(b))+b
    return bytes(out)

def check_archive(archive, parts):
    # validate our framing by decoding, plus per-file hashes
    pos=8; count=struct.unpack_from('>I',archive,pos)[0]; pos+=4
    assert count==len(parts)
    rec=[]
    for expected in parts:
        nl=struct.unpack_from('>H',archive,pos)[0];pos+=2
        name=archive[pos:pos+nl].decode();pos+=nl
        ln=struct.unpack_from('>Q',archive,pos)[0];pos+=8
        b=archive[pos:pos+ln];pos+=ln
        rec.append((name,b))
    assert pos==len(archive)
    assert [b for _,b in rec]==parts
    return [hashlib.sha256(b).hexdigest() for _,b in rec]

print('stage baseline', flush=True)
base_frame=pack_parts(blobs)
base_lzma=lzma.compress(base_frame,preset=3)
base_zlib=zlib.compress(base_frame,9)
base_bz2=bz2.compress(base_frame,9)
base_hashes=check_archive(lzma.decompress(base_lzma),blobs)

# Helpers: tokenize text-like HTML while preserving every byte outside tokens.
# We only transform ASCII word tokens in raw byte stream. A reversible escape marker is used.
word_re=re.compile(rb"[A-Za-z]{3,}")
ESC=0x1b

def encode_word_dictionary(data, vocab):
    # Marker + 2-byte id for selected words; literal ESC bytes doubled.
    ids={w:i for i,w in enumerate(vocab)}
    out=bytearray(); last=0
    for m in word_re.finditer(data):
        w=m.group(0)
        if w in ids:
            out.extend(data[last:m.start()]); out.append(ESC); out.append(1); out.extend(struct.pack('>H',ids[w])); last=m.end()
    out.extend(data[last:])
    # escape any literal marker in original non-token bytes / words
    # Above approach needs escaping marker bytes globally before replacements; implement separate safe pass instead.
    return bytes(out)

def dict_encode(data, vocab):
    # Scan tokens and non-token runs. Token: 0x1b + id (2 bytes); literal 0x1b in any raw run doubled.
    ids={w:i for i,w in enumerate(vocab)}
    out=bytearray(); p=0
    for m in word_re.finditer(data):
        raw=data[p:m.start()]
        out.extend(raw.replace(bytes([ESC]),bytes([ESC,0])))
        w=m.group(0)
        if w in ids:
            out.append(ESC); out.append(1); out.extend(struct.pack('>H',ids[w]))
        else:
            out.extend(w.replace(bytes([ESC]),bytes([ESC,0])))
        p=m.end()
    out.extend(data[p:].replace(bytes([ESC]),bytes([ESC,0])))
    return bytes(out)

def dict_decode(data, vocab):
    out=bytearray(); i=0
    while i<len(data):
        if data[i]!=ESC: out.append(data[i]);i+=1;continue
        if i+1>=len(data): raise ValueError('truncated dictionary escape')
        if data[i+1]==0: out.append(ESC);i+=2;continue
        if data[i+1]!=1 or i+3>=len(data): raise ValueError('bad dictionary code')
        idx=struct.unpack_from('>H',data,i+2)[0]
        if idx>=len(vocab): raise ValueError('bad dictionary id')
        out.extend(vocab[idx]);i+=4
    return bytes(out)

def vocab_from(parts, min_count=2, max_words=65535, min_len=3):
    c=collections.Counter()
    for b in parts:
        c.update(w for w in word_re.findall(b) if len(w)>=min_len)
    # Only include words that save bytes before secondary compression: word length > 3 byte code
    candidates=[(w,n) for w,n in c.items() if n>=min_count and len(w)>3]
    candidates.sort(key=lambda x:(-(x[1]*(len(x[0])-3)),x[0]))
    return [w for w,n in candidates[:max_words]], c

def dictionary_package(parts, vocab):
    transformed=[dict_encode(b,vocab) for b in parts]
    # Dictionary is embedded in package; each entry has 2-byte length and exact bytes.
    d=bytearray(b'K5DICT\0')+struct.pack('>I',len(vocab))
    for w in vocab: d+=struct.pack('>H',len(w))+w
    payload=pack_parts(transformed)
    archive=lzma.compress(bytes(d)+payload,preset=3)
    dec=lzma.decompress(archive)
    assert dec.startswith(bytes(d))
    payload_dec=dec[len(d):]
    # decode framed transformed streams then dictionary-expand
    trans=[];pos=8;cnt=struct.unpack_from('>I',payload_dec,pos)[0];pos+=4
    for _ in range(cnt):
        nl=struct.unpack_from('>H',payload_dec,pos)[0];pos+=2
        nm=payload_dec[pos:pos+nl].decode();pos+=nl
        ln=struct.unpack_from('>Q',payload_dec,pos)[0];pos+=8
        trans.append((nm,payload_dec[pos:pos+ln]));pos+=ln
    rebuilt=[dict_decode(b,vocab) for _,b in trans]
    assert rebuilt==parts
    return len(archive),sum(map(len,transformed)),len(d),len(payload),len(archive),rebuilt

# 5A: data-derived vocabulary dictionary, varying sizes and thresholds
print('stage 5A vocab', flush=True)
vocab,counter=vocab_from(blobs)
rows=[]
for k in [256,1024,3461,8192]:
    v=vocab[:k]
    try:
        size,trans_size,dict_size,payload_size,archive_size,rebuilt=dictionary_package(blobs,v)
        rows.append({'vocab_entries':len(v),'dictionary_bytes':dict_size,'transformed_bytes':trans_size,'framed_payload_bytes':payload_size,'total_lzma_archive_bytes':archive_size,'delta_vs_baseline_bytes':archive_size-len(base_lzma),'exact':rebuilt==blobs})
    except Exception as e: rows.append({'vocab_entries':len(v),'error':str(e)})

# 5B: cross-document word prediction entropy. Split each page into ASCII word tokens; train on 7 docs, test on held-out.
# This is an information-theoretic diagnostic only, not a coded archive.
token_re=re.compile(rb"[A-Za-z]+|[^A-Za-z]+")
def words(data): return [x.lower() for x in re.findall(rb'[A-Za-z]+',data)]
def entropy_eval(n):
    per=[]; total_bits=0; total_tokens=0; oov=0
    for j,test in enumerate(blobs):
        train=[]
        for i,b in enumerate(blobs):
            if i!=j: train.extend(words(b)[:50000])
        tw=words(test)[:10000]
        if n==1:
            c=collections.Counter(train); vocab=len(c)+1; denom=sum(c.values())+vocab
            probs={w:(v+1)/denom for w,v in c.items()}; unk=1/denom
            bits=sum(-math.log2(probs.get(w,unk)) for w in tw)
            oo=sum(w not in c for w in tw)
        else:
            # Add-alpha n-gram conditional estimate, with unknown context backed off to unigram.
            # Count context->next token pairs; smoothing over observed vocabulary + UNK.
            V=len(set(train))+1
            ctx=collections.Counter(); pair=collections.Counter()
            for seq in [train]:
                for i in range(n-1,len(seq)):
                    cxt=tuple(seq[i-n+1:i]); ctx[cxt]+=1; pair[(cxt,seq[i])]+=1
            uni=collections.Counter(train); ud=sum(uni.values())+V
            bits=0.0; oo=0
            # test contexts are within held-out document; no leakage into training
            for i,w in enumerate(tw):
                cxt=tuple(tw[max(0,i-n+1):i])
                # if shorter context, backoff to unigram
                if len(cxt)<n-1 or ctx[cxt]==0:
                    p=(uni[w]+1)/ud
                else:
                    p=(pair[(cxt,w)]+1)/(ctx[cxt]+V)
                bits-=math.log2(p)
                if w not in uni: oo+=1
        per.append({'held_out':names[j],'tokens':len(tw),'bits_per_token':bits/max(1,len(tw)),'oov_tokens':oo,'oov_rate':oo/max(1,len(tw))})
        total_bits+=bits;total_tokens+=len(tw);oov+=oo
    return {'n':n,'aggregate_bits_per_token':total_bits/max(1,total_tokens),'tokens':total_tokens,'oov_tokens':oov,'oov_rate':oov/max(1,total_tokens),'per_document':per}

entropy=[]
for n in [1,2,3,4]:
    print('stage 5B ngram',n,flush=True); entropy.append(entropy_eval(n))

# 5C: morphology transform. Recognize a conservative set of suffixes and encode stem+suffix id.
# Only transform words where stripping a suffix leaves >=3 ASCII letters. Store each occurrence with explicit markers.
suffixes=[b'ational',b'tional',b'fulness',b'ousness',b'iveness',b'ingly',b'edly',b'ation',b'ition',b'ments',b'ment',b'ness',b'less',b'able',b'ible',b'ally',b'ously',b'ive',b'ize',b'ise',b'ity',b'ies',b'ing',b'ers',b'er',b'ed',b'es',b's']
suffixes=sorted(set(suffixes),key=len,reverse=True)
suffix_re=re.compile(b'(' + b'|'.join(re.escape(x) for x in suffixes) + b')$')
# codes use 0x1c + suffix-index byte + 1-byte stem length + stem; raw words escaped if starting with marker.
M=0x1c

def morph_encode(data):
    out=bytearray();p=0; transformed=0
    for m in word_re.finditer(data):
        raw=data[p:m.start()].replace(bytes([M]),bytes([M,M]));out.extend(raw)
        w=m.group(0); chosen=None
        low=w.lower()
        sm=suffix_re.search(low)
        if sm and w.endswith(sm.group(1)) and len(w)-len(sm.group(1))>=3:
            suf=sm.group(1); chosen=(suffixes.index(suf),w[:-len(suf)],suf)
        if chosen:
            ix,stem,suf=chosen
            if len(stem)<=255:
                out.append(M);out.append(ix);out.append(len(stem));out.extend(stem);transformed+=1
            else: out.extend(w.replace(bytes([M]),bytes([M,M])))
        else: out.extend(w.replace(bytes([M]),bytes([M,M])))
        p=m.end()
    out.extend(data[p:].replace(bytes([M]),bytes([M,M])))
    return bytes(out),transformed

def morph_decode(data):
    out=bytearray(); i=0
    while i < len(data):
        j=data.find(bytes([M]),i)
        if j < 0:
            out.extend(data[i:]); break
        out.extend(data[i:j]); i=j
        if i+1 < len(data) and data[i+1] == M:
            out.append(M); i += 2; continue
        if i+2 >= len(data): raise ValueError('truncated morph token')
        ix=data[i+1]; ln=data[i+2]
        if ix >= len(suffixes) or i+3+ln > len(data): raise ValueError('bad morph token')
        out.extend(data[i+3:i+3+ln]); out.extend(suffixes[ix]); i += 3+ln
    return bytes(out)


print('stage 5C morphology',flush=True)
morph_parts=[];morph_count=0
for b in blobs:
    e,n=morph_encode(b);morph_parts.append(e);morph_count+=n
# suffix table embedded and framed transformed data compressed together
suf_blob=b'K5MORPH\0'+struct.pack('>H',len(suffixes))+b''.join(struct.pack('>B',len(s))+s for s in suffixes)
morph_frame=pack_parts(morph_parts)
print('5C transformed',sum(map(len,morph_parts)),morph_count,flush=True)
morph_archive=lzma.compress(suf_blob+morph_frame,preset=3)
print('5C compressed',len(morph_archive),flush=True)
md=lzma.decompress(morph_archive)
print('5C decompressed',len(md),flush=True)
assert md.startswith(suf_blob)
transframe=md[len(suf_blob):]
# parse frame
pos=8;cnt=struct.unpack_from('>I',transframe,pos)[0];pos+=4;decoded=[]
for _ in range(cnt):
    nl=struct.unpack_from('>H',transframe,pos)[0];pos+=2
    nm=transframe[pos:pos+nl].decode();pos+=nl
    ln=struct.unpack_from('>Q',transframe,pos)[0];pos+=8
    e=transframe[pos:pos+ln];pos+=ln
    decoded.append(morph_decode(e))
print('5C decoded',len(decoded),[len(x) for x in decoded],flush=True)
assert decoded==blobs

result={
 'corpus':{'files':names,'file_bytes':[len(b) for b in blobs],'total_bytes':orig,'sha256':[hashlib.sha256(b).hexdigest() for b in blobs]},
 'baseline':{'framed_uncompressed_bytes':len(base_frame),'lzma_preset3_archive_bytes':len(base_lzma),'zlib9_archive_bytes':len(base_zlib),'bzip2_9_archive_bytes':len(base_bz2),'lzma_exact_reconstruction':base_hashes==[hashlib.sha256(b).hexdigest() for b in blobs]},
 'category5A_vocabulary_dictionary':{'unique_word_types':len(counter),'candidate_vocab_entries':len(vocab),'tests':rows},
 'category5B_ngram_prediction_entropy':{'note':'Cross-entropy diagnostic only; no arithmetic/range-coded archive was built, so these are not compressed-size results. To bound runtime, each training document contributes its first 50,000 ASCII word tokens and each held-out document is scored on its first 10,000 tokens.','models':entropy},
 'category5C_morphology':{'suffix_inventory': [s.decode() for s in suffixes], 'transformed_word_occurrences':morph_count,'transformed_payload_bytes':sum(map(len,morph_parts)),'suffix_table_bytes':len(suf_blob),'framed_transformed_bytes':len(morph_frame),'total_lzma_archive_bytes':len(morph_archive),'delta_vs_baseline_bytes':len(morph_archive)-len(base_lzma),'exact_reconstruction':decoded==blobs,'sha256':[hashlib.sha256(b).hexdigest() for b in decoded]}
}
(ROOT/'category5_results.json').write_text(json.dumps(result,indent=2))
print(json.dumps(result,indent=2))
