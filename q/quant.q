
.quant.cliArg:{[name]
  hits:where .z.x ~\: name;
  if[0=count hits; :""];
  i:hits[0];
  if[(i+1)>=count .z.x; :""];
  :.z.x[i+1]}

.quant.instanceId:.quant.cliArg["-instanceId"]
.quant.isolatedInstance:0<count .quant.instanceId
.quant.writerToken:.quant.instanceId
.quant.instanceJson:{[]
  .j.j `instanceId`schemaVersion!(.quant.instanceId;.quant.schemaVersion)}

.quant.version:1
.quant.schemaVersion:4

.quant.allowedSources:`UPSTOX`FYERS`ZERODHA
.quant.testMode:0b
.quant.setTestMode:{[] .quant.testMode::1b}
.quant.clearTestMode:{[] .quant.testMode::0b}

quotes:([]seq:`long$();eventId:`symbol$();canonicalInstrumentId:`symbol$();
  symbol:`symbol$();source:`symbol$();exchangeNs:`long$();
  providerNs:`long$();lastTradeNs:`long$();recvNs:`long$();
  lastPx:`float$();bid:`float$();ask:`float$();volume:`float$();
  quality:`symbol$();outOfOrder:`boolean$())

trades:([]seq:`long$();canonicalInstrumentId:`symbol$();symbol:`symbol$();
  source:`symbol$();exchangeNs:`long$();price:`float$();size:`float$();
  side:`symbol$())

depth:([]seq:`long$();canonicalInstrumentId:`symbol$();symbol:`symbol$();
  exchangeNs:`long$();bid:`float$();bidQty:`float$();ask:`float$();
  askQty:`float$())

bars:([date:`date$();canonicalInstrumentId:`symbol$()]
  symbol:`symbol$();source:`symbol$();open:`float$();high:`float$();
  low:`float$();close:`float$();volume:`float$();dataVintage:`long$();
  journalSequence:`long$();journalEventId:`symbol$();
  captureSha256:`symbol$();entitlementRef:`symbol$();
  datasetManifestBytesSha256:`symbol$())

instruments:([]canonicalInstrumentId:`symbol$();symbol:`symbol$();
  isin:`symbol$();exchange:`symbol$();eligible:`boolean$();asOf:`date$())

marketStatus:([]ts:`timestamp$();canonicalInstrumentId:`symbol$();
  exchange:`symbol$();status:`symbol$())

signals:([]date:`date$();canonicalInstrumentId:`symbol$();symbol:`symbol$();
  score:`float$();strategy:`symbol$();sourceSchema:`int$())

features:([]date:`date$();canonicalInstrumentId:`symbol$();symbol:`symbol$();
  ret20:`float$();ret60:`float$();ret120:`float$();vol20:`float$();
  volSurprise:`float$();vwapDev:`float$())

.quant.seen:([eventKey:`symbol$()] eventId:`symbol$();digest:())
.quant.barSeen:([eventKey:`symbol$()] eventId:`symbol$();digest:())
.quant.eventKey:{[src;seq] `$((string src),":",string seq)}
.quant.maxSeq:0
.quant.maxSeqBySource:()!()
.quant.duplicates:0
.quant.sequenceConflicts:0
.quant.outOfOrder:0
.quant.generation:0
.quant.journalIdentity:""
.quant.setJournalIdentity:{[digest]
  text:$[10h=type digest; digest; string digest];
  if[(64<>count text) or not all text in\: "0123456789abcdef";
    :`invalid_journal_identity];
  .quant.journalIdentity::text;
  `ok}
.quant.sourceRejections:0
.quant.identityRejections:0
.quant.valueRejections:0
.quant.barRejections:0

.quant.reset:{[]
  quotes::0#quotes; trades::0#trades; depth::0#depth; bars::0#bars;
  instruments::0#instruments; marketStatus::0#marketStatus;
  signals::0#signals; features::0#features;
  .quant.seen:([eventKey:`symbol$()] eventId:`symbol$();digest:());
  .quant.barSeen:([eventKey:`symbol$()] eventId:`symbol$();digest:());
  .quant.maxSeq:0; .quant.maxSeqBySource:()!();
  .quant.duplicates:0; .quant.sequenceConflicts:0; .quant.outOfOrder:0;
  .quant.generation:0; .quant.journalIdentity:"";
  .quant.sourceRejections:0; .quant.identityRejections:0;
  .quant.valueRejections:0; .quant.barRejections:0;
  `reset}

.quant.asSymbol:{[v] v}

.quant.symbolText:{[v]
  t:type v;
  if[not t in (-11h;11h); :""];
  if[t=11h; if[1<>count v; :""]; :string first v];
  :string v}
.quant.hasSymbol:{[v] 0<count .quant.symbolText[v]}

.quant.sourceAllowed:{[src]
  allowed:.quant.allowedSources;
  if[.quant.testMode; allowed:allowed,`SYNTHETIC];
  if[not (type src) in (-11h;11h); :0b];
  if[11h=type src; if[1<>count src; :0b]; src:first src];
  :src in allowed}

.quant.digestText:{[v]
  text:.quant.symbolText[v];
  if[64<>count text; :0b];
  :all text in\: "0123456789abcdef"}

.quant.finiteFloat:{[v]
  if[not (type v) in (-5h;-6h;-7h;-8h;-9h); :0b];
  f:"f"$v;
  :(f=f) and (f<0W) and (f > -0W)}
.quant.integralNumber:{[v]
  t:type v;
  if[t in (-5h;-6h;-7h); :1b];
  if[t in (-8h;-9h); :.quant.finiteFloat[v] and (v=floor v)];
  :0b}
.quant.positiveInteger:{[v]
  if[not .quant.integralNumber[v]; :0b];
  :0 < "j"$v}

.quant.validateQuote:{[x]
  if[14<>count x; :`rejected_shape];
  if[not .quant.sourceAllowed[x 4]; :`rejected_source];
  if[not .quant.positiveInteger[x 0]; :`rejected_seq];
  if[not .quant.hasSymbol[x 1]; :`rejected_eventId];
  if[not .quant.hasSymbol[x 3]; :`rejected_identity];
  if[not all (.quant.finiteFloat[x 9];.quant.finiteFloat[x 10];
      .quant.finiteFloat[x 11]); :`rejected_price];
  if[not .quant.finiteFloat[x 12]; :`rejected_quantity];
  bid:"f"$x 10; ask:"f"$x 11;
  if[(bid<=0) or (ask<bid); :`rejected_price];
  if[("f"$x 12)<0; :`rejected_quantity];
  :0b}

.quant.validateBar:{[x]
  if[15<>count x; :`rejected_shape];
  if[not .quant.sourceAllowed[x 3]; :`rejected_source];
  if[not .quant.hasSymbol[x 1]; :`rejected_identity];
  if[not .quant.hasSymbol[x 2]; :`rejected_identity];
  if[not .quant.integralNumber[x 0]; :`rejected_date];
  d0:2000.01.01+"j"$x 0;
  if[(0N=d0) or d0<2000.01.01; :`rejected_date];
  if[not .quant.positiveInteger[x 9]; :`rejected_vintage];
  if[not .quant.positiveInteger[x 10]; :`rejected_seq];
  if[not .quant.hasSymbol[x 11]; :`rejected_eventId];
  if[not .quant.digestText[x 12]; :`rejected_capture];
  if[not .quant.hasSymbol[x 13]; :`rejected_entitlement];
  if[not .quant.digestText[x 14]; :`rejected_dataset];
  values:x[4+til 5];
  if[not all .quant.finiteFloat each values; :`rejected_price];
  o:"f"$x 4; h:"f"$x 5; l:"f"$x 6; c:"f"$x 7; v:"f"$x 8;
  if[(o<=0) or (h<=0) or (l<=0) or (c<=0); :`rejected_price];
  if[not (h>=o) and (h>=l) and (h>=c); :`rejected_ohlc];
  if[not (l<=o) and (l<=h) and (l<=c); :`rejected_ohlc];
  if[v<0; :`rejected_quantity];
  :0b}

.quant.countRejection:{[reason]
  if[reason=`rejected_source;
    .quant.sourceRejections::.quant.sourceRejections+1];
  if[reason in `rejected_identity`rejected_eventId;
    .quant.identityRejections::.quant.identityRejections+1];
  invalid:`rejected_shape`rejected_seq`rejected_price;
  invalid:invalid,`rejected_quantity`rejected_date`rejected_ohlc;
  invalid:invalid,`rejected_vintage`rejected_capture`rejected_entitlement;
  invalid:invalid,`rejected_dataset;
  if[reason in invalid;
    .quant.valueRejections::.quant.valueRejections+1];
  :reason}

.quant.countBarRejection:{[reason]
  .quant.barRejections::.quant.barRejections+1;
  if[reason=`rejected_identity;
    .quant.identityRejections::.quant.identityRejections+1];
  :reason}

.quant.ingest:{[x]
  reason:.quant.validateQuote[x];
  if[not reason~0b; :.quant.countRejection[reason]];
  seq:"j"$x 0; eid:.quant.asSymbol[x 1]; sym:.quant.asSymbol[x 2];
  cid:.quant.asSymbol[x 3]; src:.quant.asSymbol[x 4];
  ets:"j"$x 5; pts:"j"$x 6; lts:"j"$x 7; rns:"j"$x 8;
  px:"f"$x 9; bid:"f"$x 10; ask:"f"$x 11; vol:"f"$x 12;
  qual:.quant.asSymbol[x 13];
  ekey:.quant.eventKey[src;seq];
  digest:.quant.digest x;
  if[ekey in key .quant.seen;
      if[(.quant.seen[ekey]`digest)~digest;
          .quant.duplicates::.quant.duplicates+1;
          :`duplicate_identical];
      .quant.sequenceConflicts::.quant.sequenceConflicts+1;
      :`sequence_conflict];
  watermark:$[src in key .quant.maxSeqBySource; .quant.maxSeqBySource[src]; 0];
  ooo:seq<watermark;
  if[ooo; .quant.outOfOrder::.quant.outOfOrder+1;
      .quant.maxSeqBySource[src]::watermark];
  if[not ooo;
      .quant.maxSeqBySource[src]::seq;
      .quant.maxSeq::max (.quant.maxSeq;seq)];
  .quant.seen[ekey]:(`eventId`digest!(eid;digest));
  quotes::quotes upsert ([]seq:enlist seq;eventId:enlist eid;
    canonicalInstrumentId:enlist cid;symbol:enlist sym;
    source:enlist src;exchangeNs:enlist ets;providerNs:enlist pts;
    lastTradeNs:enlist lts;recvNs:enlist rns;lastPx:enlist px;
    bid:enlist bid;ask:enlist ask;
    volume:enlist vol;quality:enlist qual;outOfOrder:enlist ooo);
  `ok}

.quant.ingestBar:{[x]
  reason:.quant.validateBar[x];
  if[not reason~0b; :.quant.countBarRejection[reason]];
  d0:2000.01.01 + "j"$x 0;
  cid:.quant.asSymbol[x 1]; sym:.quant.asSymbol[x 2];
  src:.quant.asSymbol[x 3]; o:"f"$x 4; h:"f"$x 5; l:"f"$x 6;
  c:"f"$x 7; v:"f"$x 8; vintage:"j"$x 9; seq:"j"$x 10;
  eid:.quant.asSymbol[x 11]; capture:.quant.asSymbol[x 12];
  entitlement:.quant.asSymbol[x 13]; dataset:.quant.asSymbol[x 14];
  digest:.quant.digest x;
  ekey:.quant.eventKey[src;seq];
  if[ekey in key .quant.barSeen;
      if[(.quant.barSeen[ekey]`digest)~digest;
          .quant.duplicates::.quant.duplicates+1;
          :`duplicate_identical];
      .quant.sequenceConflicts::.quant.sequenceConflicts+1;
      :`sequence_conflict];
  newRow:([]date:enlist d0;canonicalInstrumentId:enlist cid;
    symbol:enlist sym;source:enlist src;open:enlist o;high:enlist h;
    low:enlist l;close:enlist c;volume:enlist v;
    dataVintage:enlist vintage;journalSequence:enlist seq;
    journalEventId:enlist eid;captureSha256:enlist capture;
    entitlementRef:enlist entitlement;
    datasetManifestBytesSha256:enlist dataset);
  existing:select from bars where date=d0,canonicalInstrumentId=cid;
  if[0<count existing;
      if[not (first existing)~newRow[0]; :`bar_vintage_conflict];
      .quant.duplicates::.quant.duplicates+1;
      :`duplicate_identical];
  .quant.barSeen[ekey]:(`eventId`digest!(eid;digest));
  bars::bars upsert newRow;
  `ok}

.quant.ingestStatus:{[ns;ex;st]
  marketStatus::marketStatus upsert
    ([]ts:enlist `timestamp$ns;
      exchange:enlist ex;status:enlist st);
  `ok}


.quant.jsonSymbol:{[d;k]
  if[not k in key d; :`];
  v:d k; t:type v;
  if[t=10h; :`$v];
  if[t=11h; if[1<>count v; :`]; :first v];
  if[t=-11h; :v];
  :`}
.quant.parseJson:{[s]
  d:@[.j.k;s;{[e] ()}];
  if[99h<>type d; :`rejected_shape];
  :d}

.quant.ingestJson:{[s]
  d:.quant.parseJson[s];
  if[99h<>type d; :d];
  .quant.ingest[((d`seq); .quant.jsonSymbol[d;`eventId];
    .quant.jsonSymbol[d;`symbol]; .quant.jsonSymbol[d;`canonicalInstrumentId];
    .quant.jsonSymbol[d;`source]; (d`exchangeNs); (d`providerNs);
    (d`lastTradeNs); (d`recvNs); (d`last); (d`bid); (d`ask);
    (d`volume); .quant.jsonSymbol[d;`quality])]}

.quant.barJsonKeys:raze(
  `date`canonicalInstrumentId`symbol`source`open`high;
  `low`close`volume`dataVintage`journalSequence`journalEventId;
  `captureSha256`entitlementRef`datasetManifestBytesSha256)
.quant.ingestBarJson:{[s]
  d:.quant.parseJson[s];
  if[99h<>type d; :d];
  if[not all (key d) in .quant.barJsonKeys;
    :.quant.countBarRejection[`rejected_shape]];
  if[.quant.integralNumber[d`journalSequence];
    if[d`journalSequence>9007199254740991;
      :.quant.countBarRejection[`rejected_seq]]];
  if[.quant.integralNumber[d`dataVintage];
    if[d`dataVintage>9007199254740991;
      :.quant.countBarRejection[`rejected_vintage]]];
  .quant.ingestBar[((d`date); .quant.jsonSymbol[d;`canonicalInstrumentId];
    .quant.jsonSymbol[d;`symbol]; .quant.jsonSymbol[d;`source];
    (d`open); (d`high); (d`low); (d`close); (d`volume);
    (d`dataVintage); (d`journalSequence);
    .quant.jsonSymbol[d;`journalEventId];
    .quant.jsonSymbol[d;`captureSha256];
    .quant.jsonSymbol[d;`entitlementRef];
    .quant.jsonSymbol[d;`datasetManifestBytesSha256])]}

.quant.counts:{[]
  `quotes`trades`depth`bars`instruments`marketStatus`signals`features!
    (count quotes;count trades;count depth;count bars;count instruments;
      count marketStatus;count signals;count features)}

.quant.state:{[]
  k:`schemaVersion`generation`maxSeq`duplicates`sequenceConflicts`outOfOrder;
  k:k,`sourceRejections`identityRejections`valueRejections`barRejections;
  k:k,`maxSeqBySource`journalIdentity;
  v:(.quant.schemaVersion;.quant.generation;.quant.maxSeq;
    .quant.duplicates;.quant.sequenceConflicts;.quant.outOfOrder;
    .quant.sourceRejections;.quant.identityRejections;
    .quant.valueRejections;.quant.barRejections;.quant.maxSeqBySource;
    .quant.journalIdentity);
  :k!v}

.quant.quotesBySymbol:{[sym] select from quotes where symbol=sym}

.quant.quoteRange:{[lo;hi] select from quotes where seq>=lo,seq<=hi}

.quant.safeRet:{[c;n;k]
  if[n<=k; :0f];
  base:c[(n-1)-k];
  if[base<=0; :0f];
  :((c[n-1])%base)-1}

.quant.featureAt:{[c;v;tp;dates;i;sym;cid]
  cp:c[til i+1]; vp:v[til i+1]; n:i+1;
  r:1_((cp%prev cp)-1);
  avgv:$[n>=20; last mavg[20;vp]; 0f];
  tpv:tp[til i+1];
  vwv:$[n>=20; last mavg[20;tpv*vp]; 0f];
  vw:$[avgv>0; vwv%avgv; cp[n-1]];
  avail:$[n<count dates; dates[n]; dates[n-1]+1];
  featureTs:`timestamp$((`long$avail)*86400000000000);
  keys1:`canonicalInstrumentId`date`symbol`featureTs`ret20`ret60`ret120;
  keys2:`vol20`volSurprise`vwapDev`dailyVwapProxyDev;
  (keys1,keys2)!
    (cid; dates[n-1]; sym; featureTs; .quant.safeRet[cp;n;20];
      .quant.safeRet[cp;n;60]; .quant.safeRet[cp;n;120];
      $[n>=21; last mdev[20;r]; $[count r>0; dev r; 0f]];
      $[avgv>0; ((last vp)%avgv)-1; 0f];
      $[vw>0; ((last cp)%vw)-1; 0f];
      $[vw>0; ((last cp)%vw)-1; 0f])}

.quant.barKeys:{[]
  :exec distinct canonicalInstrumentId from bars}

.quant.seriesFeatureHistory:{[cid]
  b:`date xasc select from bars where canonicalInstrumentId=cid;
  if[1<count distinct exec datasetManifestBytesSha256 from b;
    :`mixed_dataset_vintage];
  n:count b;
  if[n<2; :()];
  sym:last exec symbol from b;
  rows:(); i:0;
  do[n; rows:rows,enlist .quant.featureAt[
        exec close from b; exec volume from b;
        ((exec high from b)+(exec low from b)+(exec close from b))%3;
        exec date from b; i; sym; cid];
    i:i+1];
  :rows}

.quant.featureHistory:{[]
  cids:.quant.barKeys[];
  if[0=count cids; :()];
  series:.quant.seriesFeatureHistory each cids;
  if[any -11h=type each series; :`mixed_dataset_vintage];
  rows:raze series;
  if[0=count rows; :()];
  :raze {[row]
    ([]canonicalInstrumentId:enlist row`canonicalInstrumentId;
      date:enlist row`date; symbol:enlist row`symbol;
      featureTs:enlist row`featureTs; ret20:enlist row`ret20;
      ret60:enlist row`ret60; ret120:enlist row`ret120;
      vol20:enlist row`vol20; volSurprise:enlist row`volSurprise;
      vwapDev:enlist row`vwapDev;
      dailyVwapProxyDev:enlist row`dailyVwapProxyDev)} each rows}

.quant.latestForSymbol:{[h;cid;sym]
  s:select from h where canonicalInstrumentId=cid,symbol=sym;
  :select from s where featureTs=max featureTs}

.quant.featureTable:{[]
  h:.quant.featureHistory[];
  if[-11h=type h; :h];
  if[0=count h; :()];
  k:distinct ([]canonicalInstrumentId:h`canonicalInstrumentId;
    symbol:h`symbol);
  :raze {[state;row]
    .quant.latestForSymbol[state;row`canonicalInstrumentId;row`symbol]}[h;]
    each k}

.quant.asofFeatures:{[]
  quotes2:`canonicalInstrumentId`symbol`featureTs xasc
    select seq,canonicalInstrumentId,symbol,
      featureTs:`timestamp$exchangeNs,lastPx from quotes;
  h:.quant.featureHistory[];
  if[-11h=type h; :h];
  if[0=count quotes2; :`no_data];
  if[0=count h; :`no_data];
  h:`canonicalInstrumentId`symbol`featureTs xasc h;
  :aj[`canonicalInstrumentId`symbol`featureTs; quotes2; h]}

.quant.breadth:{[]
  f:.quant.featureTable[];
  if[-11h=type f; :f];
  if[0=count f; :`no_data];
  (`long$sum f`ret20>0)%count f}

.quant.pathString:{[v] $[10h=type v; v; string v]}
.quant.filePath:{[dir;name] hsym `$((string dir),"/",string name)}

.quant.pathAlphabet:"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
.quant.pathAlphabet,:"0123456789._:-"
.quant.canonicalPath:{[p]
  s:.quant.pathString p;
  if[not count s; :""];
  if[s like ":*"; s:1_s];
  s:$[s like "/*"; s; (first system "pwd"),"/",s];
  segments:"/" vs s;
  valid:{[x]
    if[0=count x; :0b];
    :all ((.quant.pathAlphabet?x)<count .quant.pathAlphabet)};
  kept:segments where 0<count each segments;
  if[not all (valid each kept); :""];
  if[any ({[x] x ~ ".."} each kept); :""];
  :"/", "/" sv kept}
.quant.safePath:{[p] 0<count .quant.canonicalPath[p]}
.quant.hdbRootArg:.quant.cliArg["-hdbRoot"]
.quant.hdbRoot:$[count .quant.hdbRootArg;
  .quant.canonicalPath .quant.hdbRootArg; ""]
.quant.pathAllowed:{[p]
  c:.quant.canonicalPath p;
  root:.quant.hdbRoot;
  if[(0=count c) or (0=count root); :0b];
  :(c~root) or (c like root,"/*")}
.quant.checkedSystem:{[cmd]
  r:@[system;cmd;{`q_system_error}];
  ((type r)=0h) and (0=count r)}
.quant.sync:{[] .quant.checkedSystem["sync"]}

.quant.quotePath:{[p]
  c:.quant.canonicalPath p;
  if[not count c; '`unsafe_path];
  :"'",c,"'"}

.quant.quantBin:{[] .quant.cliArg["-quantBin"]}
.quant.executableAlphabet:
  "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/._-"
.quant.safeExecutable:{[tool]
  p:$[10h=type tool; tool; string tool];
  if[not p like "/*"; :0b];
  if[not all p in\: .quant.executableAlphabet; :0b];
  :not (p like "*..*")}
.quant.shellQuote:{[arg]
  s:$[10h=type arg; arg; string arg];
  if[any s in " ;$&|`"; '`unsafe_argument];
  :"'", s, "'"}
.quant.commandPath:{[]
  tool:.quant.quantBin[];
  if[not count tool; tool:.quant.canonicalPath "build/quant"];
  if[not .quant.safeExecutable[tool]; '`unsafe_executable];
  c:.quant.canonicalPath tool;
  :$[c like "/*"; c; (first system "pwd"),"/",c]}
.quant.fileDigest:{[path]
  c:.quant.canonicalPath path;
  tmpRoot:.quant.canonicalPath "data/cache/qtmp";
  if[not (.quant.pathAllowed[path] or (c like tmpRoot,"/*")); '`unsafe_path];
  tool:.quant.commandPath[];
  out:@[system;((.quant.shellQuote tool)," digest ",
    .quant.quotePath path);{`q_digest_error}];
  if[not (type out) in (0h;10h); '`digest_failed];
  if[0=count out; '`digest_failed];
  :$[10h=type out; out; first out]}
.quant.digestCounter:0
.quant.digest:{[x]
  tool:.quant.commandPath[];
  .quant.digestCounter::.quant.digestCounter+1;
  out:@[system;((.quant.shellQuote tool)," mktemp qdigest");
    {`q_mktemp_error}];
  if[(type out)<>0h; '`digest_failed];
  if[0=count out; '`digest_failed];
  tmp:first out;
  hsym[`$tmp] set .j.j x;
  digest:.quant.fileDigest[tmp];
  .quant.checkedSystem[("rm -f ",.quant.quotePath tmp)];
  :digest}
.quant.syncFile:{[path]
  tool:.quant.commandPath[];
  r:@[system;((.quant.shellQuote tool)," fsync ",
              .quant.quotePath path);{`q_fsync_error}];
  :((type r)=0h) and (1=count r) and ((first r) ~ "ok")}
.quant.generationDir:{[p;g] `$((.quant.pathString p),"/gen-",string g)}
.quant.currentGeneration:{[p]
  pointer:.quant.filePath[hsym `$(.quant.pathString p);`current];
  if[0=count key pointer; :0];
  :get pointer}
.quant.componentNames:`quotes`bars`features`seen`barSeen`state`meta

.quant.verifyComponent:{[p;g;acc;name]
  if[not acc; :0b];
  if[not name in .quant.componentNames; :0b];
  root:hsym .quant.generationDir[p;g];
  path:.quant.filePath[root;name];
  if[0=count key path; :0b];
  component:@[get;path;{::}];
  if[component~(::); :0b];
  m:get .quant.filePath[root;`manifest];
  expected:(m`components)[name];
  :((count component);.quant.digest component)~expected}

.quant.verifyGeneration:{[p;g]
  root:hsym .quant.generationDir[p;g];
  manifestPath:.quant.filePath[root;`manifest];
  if[0=count key manifestPath; :0b];
  m:get manifestPath;
  componentNames:key (m`components);
  schema:.quant.schemaVersion;
  manifestGeneration:(m`generation);
  expectedCount:count .quant.componentNames;
  if[(m`schemaVersion)<>schema; :0b];
  if[manifestGeneration<>g; :0b];
  if[(count componentNames)<>expectedCount; :0b];
  :.quant.verifyComponent[p;g]/[1b;.quant.componentNames]}


.quant.ownerPath:{[p] .quant.canonicalPath[p],"/.writer.lock/owner"}
.quant.validPid:{[text]
  if[not (count text)>0; :0b];
  if[0=count text; :0b];
  if[not all ((("0123456789")?text)<10); :0b];
  pid:"J"$text;
  :(pid>0) and (pid<999999999)}

.quant.lockState:{[p]
  lock:.quant.canonicalPath[p],"/.writer.lock";
  if[not .quant.checkedSystem[("test -d ",(.quant.quotePath lock))]; :`absent];
  owner:.quant.ownerPath p;
  if[not .quant.checkedSystem[("test -f ",
      (.quant.quotePath owner))]; :`orphan];
  record:@[get;hsym `$owner;{::}];
  if[record~(::); :`orphan];
  if[not .quant.validPid[string record`pid]; :`orphan];
  :`owned}

.quant.checkedRemoveLock:{[p]
  lock:.quant.canonicalPath[p],"/.writer.lock";
  if[0=count key hsym `$lock; :1b];
  ok:.quant.checkedSystem[("rm -rf ",.quant.quotePath lock)];
  :ok and (0=count key hsym `$lock)}

.quant.staleLockRecovery:{[p]
  if[not .quant.pathAllowed[p]; :0b];
  state:.quant.lockState p;
  if[state=`absent; :1b];
  if[state=`orphan; :0b];
  record:@[get;hsym `$(.quant.ownerPath p);{::}];
  if[record~(::); :0b];
  pid:string record`pid;
  if[not .quant.validPid pid; :0b];
  host:$[10h=type record`host; record`host; string record`host];
  current:first system "hostname";
  if[not (host ~ current); :0b];
  alive:@[system;("kill -0 ",pid," 2>/dev/null");{`q_process_missing}];
  processAlive:((type alive)=0h) and (0=count alive);
  if[processAlive; :0b];
  :.quant.checkedRemoveLock p}

.quant.writerAcquire:{[p]
  if[not .quant.pathAllowed[p]; :0b];
  c:.quant.canonicalPath p;
  if[(0=count c) or (0=count .quant.writerToken); :0b];
  if[not .quant.staleLockRecovery[c]; :0b];
  lock:c,"/.writer.lock";
  created:@[system;("mkdir ",.quant.quotePath lock);{`q_system_error}];
  if[not ((type created)=0h) and (0=count created); :0b];
  owner:.quant.ownerPath c;
  pid:.z.i;
  record:`pid`host`token`createdMs!(
    pid; first system "hostname"; .quant.writerToken; .z.p);
  .[set; (hsym `$owner; record); {::}];
  readback:@[get;hsym `$owner;{::}];
  if[readback~(::); .quant.checkedRemoveLock[c]; :0b];
  ok:(readback[`pid] ~ pid) and (readback[`token] ~ .quant.writerToken) and
    .quant.validPid[string readback`pid];
  if[not ok; .quant.checkedRemoveLock[c]; :0b];
  1b}
.quant.writerRelease:{[p]
  if[not .quant.pathAllowed[p]; '`unsafe_path];
  owner:.quant.ownerPath p;
  if[0=count key hsym `$owner; :1b];
  record:@[get;hsym `$owner;{::}];
  if[record~(::); '`writer_release_failed];
  if[(record[`pid] <> .z.i) or not (record[`token] ~ .quant.writerToken);
    '`writer_owner_mismatch];
  ok:.quant.checkedRemoveLock[p];
  if[not ok; '`writer_release_failed];
  ::}

.quant.recoverOrphanLock:{[p]
  if[not .quant.pathAllowed[p]; '`unsafe_path];
  if[.quant.lockState[p]<>`orphan; :0b];
  :.quant.checkedRemoveLock p}

.quant.testBars:{[]
  if[not .quant.isolatedInstance; '`test_only];
  select from bars}
.quant.testSetCheckpointSchemaVersion:{[p;version]
  if[not .quant.isolatedInstance; '`test_only];
  if[not .quant.pathAllowed[p]; '`unsafe_path];
  if[not .quant.positiveInteger[version]; '`invalid_schema_version];
  gen:.quant.currentGeneration[p];
  if[gen<=0; '`invalid_checkpoint];
  root:hsym .quant.generationDir[p;gen];
  manifestPath:.quant.filePath[root;`manifest];
  if[0=count key manifestPath; '`invalid_checkpoint];
  manifest:get manifestPath;
  manifest[`schemaVersion]:"j"$version;
  manifestPath set manifest;
  `ok}
.quant.testSetOwner:{[owner;record]
  if[not .quant.isolatedInstance; '`test_only];
  if[not .quant.pathAllowed[owner]; '`unsafe_path];
  path:.quant.pathString owner;
  .[set;(hsym `$path;record);{::}];
  `ok}
.quant.testMakeLock:{[p]
  if[not .quant.isolatedInstance; '`test_only];
  if[not .quant.pathAllowed[p]; :0b];
  lock:.quant.canonicalPath[p],"/.writer.lock";
  :.quant.checkedSystem[("mkdir -p ",.quant.quotePath lock)]}

.quant.persist:{[path]
  p:.quant.pathString path;
  if[not .quant.safePath p; :`unsafe_path];
  if[not .quant.pathAllowed[p]; :`unsafe_path];
  featureSnapshot:.quant.featureHistory[];
  if[-11h=type featureSnapshot; :featureSnapshot];
  c:.quant.canonicalPath p;
  if[not .quant.checkedSystem[("mkdir -p ",.quant.quotePath c)];
      :`mkdir_failed];
  if[not .quant.writerAcquire[c]; :`writer_busy];
  .quant.activePath::c;
  writeAll:{[c]
    gen:.quant.currentGeneration[c]+1;
    genText:string `long$gen;
    stagedPath:c,"/gen-",genText,".staging";
    finalPath:c,"/gen-",genText;
    if[.quant.checkedSystem[("test -d ",(.quant.quotePath finalPath))];
        :`generation_conflict];
    if[not .quant.checkedSystem[("mkdir ",.quant.quotePath stagedPath)];
        :`staging_failed];
    root:hsym `$stagedPath;
    .quant.generation::gen;
    savedQuotes:quotes; savedBars:bars;
    savedFeatures:featureSnapshot; savedSeen:.quant.seen;
    savedBarSeen:.quant.barSeen;
    savedState:.quant.state[];
    savedMeta:(savedState;.quant.counts[]);
    savedValues:(savedQuotes;savedBars;savedFeatures;savedSeen;savedBarSeen;
      savedState;savedMeta);
    digests:();
    i:0;
    do[count .quant.componentNames;
      name:.quant.componentNames[i];
      path:.quant.filePath[root;name];
      path set savedValues[i];
      if[not .quant.syncFile[string path]; :`component_sync_failed];
      digests,:enlist (count savedValues[i];.quant.digest savedValues[i]);
      i:i+1];
    components:.quant.componentNames!digests;
    manifest:`schemaVersion`generation`components!(
      .quant.schemaVersion;gen;components);
    (.quant.filePath[root;`manifest]) set manifest;
    if[not .quant.syncFile[string .quant.filePath[root;`manifest]];
        :`manifest_sync_failed];
    if[not .quant.checkedSystem[
        ("mv -f ",(.quant.quotePath stagedPath)," ",
          (.quant.quotePath finalPath))];
        :`generation_publish_failed];
    if[not .quant.syncFile[finalPath]; :`generation_sync_failed];
    (.quant.filePath[hsym `$c;`currentTmp]) set gen;
    pointer:.quant.canonicalPath[c,"/currentTmp"];
    if[not .quant.syncFile[pointer]; :`pointer_sync_failed];
    if[not .quant.checkedSystem[
        ("mv -f ",(.quant.quotePath pointer)," ",
          (.quant.quotePath[c,"/current"]))];
        :`pointer_publish_failed];
    if[not .quant.syncFile[.quant.canonicalPath[c,"/current"]];
        :`parent_sync_failed];
    :`persisted};
  result:@[writeAll;c;{[err] .quant.writerRelease[.quant.activePath]; 'err}];
  .quant.writerRelease[.quant.activePath];
  :result}


.quant.stagingNameValid:{[name]
  s:$[10h=type name; name; string name];
  if[(count s)<13; :0b];
  if[not ("gen-" ~ 4#s); :0b];
  if[not (".staging" ~ (-8)#s); :0b];
  digits:(count s)-12;
  if[digits<1; :0b];
  core:digits#4_s;
  if[not all core in\: "0123456789"; :0b];
  :1b}
.quant.removeStaged:{[path;name]
  if[not .quant.stagingNameValid[name]; :0b];
  target:.quant.quotePath[(.quant.canonicalPath path),"/",string name];
  tool:.quant.commandPath[];
  r:@[system;((.quant.shellQuote tool)," rmrf ",target);
    {`q_remove_error}];
  ok:((type r)=0h) and (1=count r) and (first r like "ok*");
  if[ok; .quant.sync[]];
  :ok}
.quant.recoverOrphans:{[p]
  path:.quant.pathString p;
  if[not .quant.safePath path; :`unsafe_path];
  if[not .quant.pathAllowed[path]; :`unsafe_path];
  if[0=count key hsym `$(.quant.canonicalPath path); :0];
  names:key hsym `$(.quant.canonicalPath path);
  staged:names where .quant.stagingNameValid each names;
  results:.quant.removeStaged[path] each staged;
  if[not all results; '`orphan_cleanup_failed];
  count staged}

.quant.loadHistorical:{[path]
  p:.quant.pathString path;
  if[not .quant.pathAllowed[p]; :`unsafe_path];
  gen:.quant.currentGeneration[p];
  if[gen<=0; :`invalid_checkpoint];
  if[not .quant.verifyGeneration[p;gen]; :`invalid_checkpoint];
  root:hsym .quant.generationDir[p;gen];
  hQuotes:get .quant.filePath[root;`quotes];
  hBars:get .quant.filePath[root;`bars];
  hFeatures:get .quant.filePath[root;`features];
  hMeta:get .quant.filePath[root;`meta];
  hSeen:get .quant.filePath[root;`seen];
  hBarSeen:get .quant.filePath[root;`barSeen];
  hState:get .quant.filePath[root;`state];
  `quotes`bars`features`seen`barSeen`state`meta!
    (hQuotes;hBars;hFeatures;hSeen;hBarSeen;hState;hMeta)}

.quant.recover:{[path]
  p:.quant.pathString path;
  if[not .quant.pathAllowed[p]; :`unsafe_path];
  gen:.quant.currentGeneration[p];
  if[gen<=0; :`invalid_checkpoint];
  if[not .quant.verifyGeneration[p;gen]; :`invalid_checkpoint];
  root:hsym .quant.generationDir[p;gen];
  hState:get .quant.filePath[root;`state];
  quotes::get .quant.filePath[root;`quotes];
  bars::get .quant.filePath[root;`bars];
  features::get .quant.filePath[root;`features];
  .quant.seen::get .quant.filePath[root;`seen];
  .quant.barSeen::get .quant.filePath[root;`barSeen];
  .quant.maxSeq::hState`maxSeq;
  .quant.maxSeqBySource::hState`maxSeqBySource;
  .quant.duplicates::hState`duplicates;
  .quant.sequenceConflicts::hState`sequenceConflicts;
  .quant.outOfOrder::hState`outOfOrder;
  .quant.sourceRejections::hState`sourceRejections;
  .quant.identityRejections::hState`identityRejections;
  .quant.valueRejections::hState`valueRejections;
  .quant.barRejections::hState`barRejections;
  .quant.generation::hState`generation;
  .quant.journalIdentity::hState`journalIdentity;
  .quant.recoveryWatermark::.quant.maxSeq;
  `recovered}

.quant.recoverJson:{[path] .j.j .quant.recover[path]}

.quant.dbStatus:{[]
  `version`schemaVersion`tables!(".quant.version";.quant.schemaVersion;
    key .quant.counts[])}

.quant.countsJson:{[] .j.j .quant.counts[]}
.quant.stateJson:{[] .j.j .quant.state[]}
.quant.featuresJson:{[] .j.j .quant.featureTable[]}
.quant.dbStatusJson:{[] .j.j .quant.dbStatus[]}
.quant.historicalJson:{[p] .j.j .quant.loadHistorical[p]}
.quant.quoteColumnsJson:{[] .j.j cols quotes}
.quant.barColumnsJson:{[] .j.j cols bars}
.quant.firstQuoteCanonicalIdJson:{[]
  .j.j $[0=count quotes; "";
    string first exec canonicalInstrumentId from quotes]}
.quant.firstBarCanonicalIdJson:{[]
  .j.j $[0=count bars; "";
    string first exec canonicalInstrumentId from bars]}

.quant.selfTestPayload:{[]
  (1j;`selftest_event;`SELFTEST;`$"NSE-CASH-SELFTEST";`SYNTHETIC;
    1j;1j;1j;1j;100.0;99.9;100.1;10.0;`ok)}

.quant.selfTest:{[]
  savedQuotes:quotes;
  savedSeen:.quant.seen;
  savedMaxSeq:.quant.maxSeq;
  savedMaxBySource:.quant.maxSeqBySource;
  savedMode:.quant.testMode;
  savedSrc:.quant.sourceRejections;
  savedIdent:.quant.identityRejections;
  savedValue:.quant.valueRejections;
  savedDup:.quant.duplicates;
  savedConflict:.quant.sequenceConflicts;
  savedOoo:.quant.outOfOrder;
  savedDigest:.quant.digest;
  .quant.digest::{[x] `selftest_digest};
  run:{[unused]
    p:.quant.selfTestPayload[];
    while[.quant.eventKey[`SYNTHETIC;p[0]] in key .quant.seen;
      p[0]:p[0]+1];
    .quant.testMode::0b;
    before:count quotes;
    src0:.quant.sourceRejections;
    r0:.quant.ingest[p];
    prodRejected:(r0=`rejected_source) and (count quotes)=before and
      (.quant.sourceRejections)=src0+1;
    badIdentity:p;
    badIdentity[3]:`;
    badIdentity[4]:`UPSTOX;
    ident0:.quant.identityRejections;
    rId:.quant.ingest[badIdentity];
    idRejected:(rId=`rejected_identity) and (count quotes)=before and
      (.quant.identityRejections)=ident0+1;
    .quant.setTestMode[];
    r1:.quant.ingest[p];
    accepted:(r1=`ok) and (count quotes)=before+1;
    :`prodRejected`identityRejected`accepted!
      (prodRejected;idRejected;accepted)};
  outcome:@[run;0;{`self_test_error}];
  quotes::savedQuotes;
  .quant.seen::savedSeen;
  .quant.maxSeq::savedMaxSeq;
  .quant.maxSeqBySource::savedMaxBySource;
  .quant.testMode::savedMode;
  .quant.sourceRejections::savedSrc;
  .quant.identityRejections::savedIdent;
  .quant.valueRejections::savedValue;
  .quant.duplicates::savedDup;
  .quant.sequenceConflicts::savedConflict;
  .quant.outOfOrder::savedOoo;
  .quant.digest::savedDigest;
  if[99h<>type outcome; '`self_test_failed];
  result:((key outcome),`stateRestored)!
    ((value outcome),(quotes~savedQuotes));
  if[not all value result; '`self_test_failed];
  :result}

.quant.productionIpcCalls:raze (
  `.quant.instanceJson`.quant.countsJson`.quant.stateJson`.quant.featuresJson;
  `.quant.dbStatusJson`.quant.historicalJson`.quant.recoverJson;
  `.quant.ingest`.quant.ingestBar`.quant.ingestBarJson`.quant.persist;
  `.quant.recoverOrphans`.quant.setJournalIdentity)
.quant.isolatedIpcCalls:raze (
  `.quant.instanceId`.quant.testMode`.quant.commandPath`.quant.selfTest;
  `.quant.reset`.quant.setTestMode`.quant.clearTestMode`.quant.recover;
  `.quant.currentGeneration`.quant.fileDigest`.quant.safePath`.quant.lockState;
  `.quant.safeExecutable;
  `.quant.writerAcquire`.quant.writerRelease`.quant.staleLockRecovery;
  `.quant.recoverOrphanLock`.quant.stagingNameValid`.quant.removeStaged;
  `.quant.featureTable`.quant.featureHistory`.quant.asofFeatures;
  `.quant.quoteColumnsJson`.quant.barColumnsJson;
  `.quant.firstQuoteCanonicalIdJson`.quant.firstBarCanonicalIdJson;
  `.quant.counts`.quant.state`.quant.testBars;
  `.quant.testSetCheckpointSchemaVersion`.quant.testSetOwner;
  `.quant.testMakeLock)
.quant.pykxContextFn:raze(
  "k){x:. x;$[99h<@x;:`$\"_pykx_fn_marker\";99h~@x;";
  "if[` in!x;if[(::)~x`;:`$\"_pykx_ctx_marker\"]]]x}")
.quant.safeContextFqn:{[v]
  text:$[10h=type v; v; string v];
  if[text in ("";".q";".z";".quant";".quant.instanceId";
    ".quant.schemaVersion";".quant.loaded";".quant.testMode"); :1b];
  :0b}
.quant.inlineLiteralSafe:{[text]
  if["[]"~(-2)#text; :1b];
  open:text ss "[";
  if[0=count open; :1b];
  quotes:text ss "\"";
  if[2<>count quotes; :0b];
  if[quotes[0]<>open[0]+1; :0b];
  if[quotes[1]<>(count text)-2; :0b];
  :1b}
.quant.ipcInvoke:{[request]
  if[10h=type request;
    if[request~.quant.pykxContextFn; :value request]];
  if[0h=type request;
    if[(1=count request) and (request[0]~.quant.pykxContextFn);
      :value request];
    if[(2=count request) and (request[0]~"key"); :value request];
    if[(2=count request) and (request[0]~.quant.pykxContextFn);
      if[.quant.safeContextFqn[request[1]]; :value request]]];
  isString:10h=type request;
  isCall:(0h=type request) and (0<count request) and
    (10h=type request[0]);
  if[not isString or isCall; '`ipc_typed_request_required];
  name:$[isString; request; request[0]];
  if[not .quant.inlineLiteralSafe[name]; '`ipc_inline_expression_rejected];
  name:first "[" vs name;
  name:$["[]"~(-2)#name; -2_name; name];
  allowed:.quant.productionIpcCalls;
  if[.quant.isolatedInstance; allowed:allowed,.quant.isolatedIpcCalls];
  if[not (`$name) in allowed; '`ipc_request_not_authorized];
  if[isCall; :(value name) . 1_request];
  :value request}
.z.pg:.quant.ipcInvoke
.z.ps:.quant.ipcInvoke

.quant.loaded:1b
