export const mock = String.raw`
import fs from 'node:fs'
const a=process.argv.slice(2),[cmd,id]=a
const db=JSON.parse(fs.readFileSync('db'))
const out=x=>console.log(JSON.stringify(x))
fs.appendFileSync('log',JSON.stringify(a)+'\n')
if(db.steal&&cmd==='brief')fs.writeFileSync('bridge.lock',JSON.stringify({lockToken:'different'}))
if(cmd==='read'||cmd==='diff'){
 if(!['today','scratch'].includes(id))process.exit(8)
 if(cmd==='diff'&&db.diff){out(db.diff);process.exit(0)}
 if(cmd==='diff'){console.error('SNAPSHOT_EXPIRED');process.exit(1)}
 out(db[id])
}else if(cmd==='replace'){
 const p=JSON.parse(fs.readFileSync(a[2]))
 const intent=JSON.parse(fs.readFileSync('ledger.json')).notes.today.replaceIntent
 if(!intent||intent.requestId!==p.requestId)process.exit(9)
 if(db.crashBefore)process.exit(7)
 if(p.noteId!=='today'||p.archivePrevious!==true)process.exit(8)
 const payload=JSON.stringify([p.blocks,p.archivePrevious])
 db.receipts??={}
 ;(db.requests??=[]).push(p)
 if(db.stealReplace)fs.writeFileSync('bridge.lock',JSON.stringify({lockToken:'other'}))
 if(db.receipts[p.requestId]){
   if(db.receipts[p.requestId]!==payload)process.exit(6)
   fs.writeFileSync('db',JSON.stringify(db))
   out(db.today);process.exit(0)
 }
 if(p.expectedRev!==db.today.rev||p.expectedToken!==db.today.casToken)process.exit(5)
 fs.writeFileSync('request',JSON.stringify(p))
 db.receipts[p.requestId]=payload
 db.archives=(db.archives||0)+1
 Object.assign(db.today,{blocks:p.blocks,rev:p.expectedRev+(db.step||1),contentHash:'aaaaaaaaaaaaaaaa',casToken:'new'})
 if(db.bad)db.today.blocks[0].text='unexpected'
 fs.writeFileSync('db',JSON.stringify(db));if(db.crashAfter)process.exit(7);out(db.today)
}else if(cmd==='focus')out(db.workspace||{projects:[db.group||{event:{id:'33333333-3333-4333-8333-333333333333',isEventFocused:true}}]})
else if(cmd==='list')out({events:[]})
else if(cmd==='brief')out(db.brief||{})
else if(cmd==='show')out(db.events?.[id]||(id!=="box"&&db.event)||{id,archivedAt:db.archived||null,revision:db.revision||3,title:'Real event',tasks:['11111111-1111-4111-8111-111111111111','22222222-2222-4222-8222-222222222222'].map(x=>({id:x,eventId:db.wrongEvent?'other':id,title:(db.titles||['task','another'])[x.startsWith('1')?0:1],archivedAt:db.taskArchived||null}))})
else if(cmd==='task'||cmd==='comment'){
 const l=JSON.parse(fs.readFileSync('ledger.json'))
 const n=l.notes[cmd==='task'?'scratch':'today']
 if(!Object.values(n.pendingIntents).some(i=>i.idempotencyKey===a.at(-1)))process.exit(9)
 if(cmd==='task'&&db.revision===4&&a[a.indexOf('--expected-revision')+1]!=='3')process.exit(4)
 if(db.fail===cmd)process.exit(2)
 if(db.lose===cmd){
   db.lost=a
   fs.writeFileSync('db',JSON.stringify(db));process.exit(7)
 }
 if(db.lost&&db.lost.at(-1)===a.at(-1)&&JSON.stringify(db.lost)!==JSON.stringify(a))process.exit(8)
 out({ok:true})
}else process.exit(7)
`;

export function isolatedEnv(dir) {
  return {
    SystemRoot: process.env.SystemRoot,
    PATH: process.env.PATH,
    HOME: dir,
    USERPROFILE: dir,
    LOCALAPPDATA: dir,
    APPDATA: dir,
    TEMP: dir,
    TMP: dir,
    TMPDIR: dir,
  };
}
