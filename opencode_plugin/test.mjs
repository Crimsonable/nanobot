import assert from "node:assert/strict"
import { test } from "node:test"
import { spawnSync } from "node:child_process"
import * as fs from "node:fs"
import * as os from "node:os"
import * as path from "node:path"
import { pathToFileURL } from "node:url"
import { build } from "esbuild"
import { applyPermissions, visibleSkill, workspaceInstructions } from "./dist/permissions.mjs"
import plugin from "./dist/index.mjs"
import { Schema } from "effect"
import { Config } from "@opencode/schema/config"
import { createHash, createCipheriv, randomBytes } from "node:crypto"

test("deployed model configuration uses only native V2 fields",()=>{
  const config=JSON.parse(fs.readFileSync(new URL("../deploy/environments/reference/common/web-test/config/opencode-server.json",import.meta.url),"utf8"))
  Schema.decodeUnknownSync(Config.Info)(config,{onExcessProperty:"error"})
  assert.ok(config.skills.includes(".agents/skills"))
})

test("request routes preserve credentials across queued inputs and child prompts",async t=>{
  const {root,workspace}=fixture(t), hooks={}, registrations=[]
  const savedEnv={...process.env},savedFetch=globalThis.fetch
  t.after(()=>{process.env=savedEnv;globalThis.fetch=savedFetch})
  const state=path.join(root,"state"), secrets=path.join(state,"request-models"), key=randomBytes(32)
  fs.mkdirSync(secrets,{recursive:true});fs.writeFileSync(path.join(secrets,".key"),key)
  const permissions=path.join(root,"permissions.yaml");fs.writeFileSync(permissions,"{}")
  process.env.MANAGED_BUCKET=JSON.stringify({behavior:"pool",frontend_id:"web",bucket_id:"b",permissions_file:permissions,
    common_root:path.join(root,"common"),workspace_root:path.join(root,"users"),state_root:state,
    opencode:{port:4096,config_file:path.join(root,"model.json"),plugin_dir:path.join(root,"plugin"),context_root:path.join(root,"context")},
    sandbox:{},limits:{file_bytes:1000,spool_bytes:10000}})
  let input
  function select(id,provider,options={}) {
    const reference=createHash("sha256").update(id).digest("hex")
    const model={provider,baseURL:"https://"+id+".example/v1",apiKey:id+"-secret",model:id+"-model",contextWindow:32768,maxOutputTokens:8192,...options}
    const nonce=randomBytes(12),cipher=createCipheriv("aes-256-gcm",key,nonce)
    cipher.setAAD(Buffer.from(reference))
    const ciphertext=Buffer.concat([cipher.update(JSON.stringify(model)),cipher.final()])
    fs.writeFileSync(path.join(secrets,reference+".json"),JSON.stringify({version:1,nonce:nonce.toString("base64"),
      ciphertext:ciphertext.toString("base64"),tag:cipher.getAuthTag().toString("base64")}))
    input={request_id:id,deadline_at:Date.now()/1000+60,model_config_ref:reference}
    return reference
  }
  globalThis.fetch=async()=>new Response(JSON.stringify({data:[{id:"input",type:"user",metadata:{managed:input}}],cursor:{}}))
  const ctx={location:{directory:workspace},
    session:{get:async({sessionID})=>({id:sessionID,...(sessionID==="child"?{parentID:"root"}:{}),
      location:{directory:workspace},metadata:{managed:{frontend_id:"web",user_id:"alice",identity_id:"identity"}}}),
      hook:async(name,fn)=>{const previous=hooks[name];hooks[name]=async event=>{await previous?.(event);await fn(event)}}},
    model:{transform:async fn=>{fn({update:(provider,id,change)=>{const model={};change(model);registrations.push({provider,id,...model})}})}},
    permission:{hook:async()=>{}},skill:{transform:async fn=>fn({list:()=>[]})},
    tool:{hook:async()=>{},transform:async fn=>fn({list:()=>[],add:()=>{}})}}
  await plugin.setup(ctx)
  const first=select("first","openai-compatible",{name:"Display name",contextWindow:1048576,maxOutputTokens:327680,
    reasoningEffort:"high",inputModalities:["text","pdf"],outputModalities:["text","audio"]})
  const primary={sessionID:"root",kind:"primary",model:{providerID:"default",id:"default-model"}}
  await hooks["experimental.model.resolve"](primary)
  const registered=registrations[0]
  assert.equal(registered.modelID,"first-model")
  assert.equal(registered.name,"Display name")
  assert.deepEqual(registered.limit,{context:1048576,output:327680})
  assert.deepEqual(registered.settings,{apiKey:false,baseURL:"https://first.example/v1",transport:"http",reasoningEffort:"high"})
  assert.deepEqual(registered.capabilities,{tools:true,input:["text","pdf"],output:["text","audio"]})
  const child={sessionID:"child",metadata:{}}
  await hooks.prompt(child)
  assert.equal(child.metadata.managed.model_config_ref,first)
  assert.equal(child.metadata.managed.request_id,"first")
  select("second","anthropic")
  for(const kind of ["primary","compaction","title","generate"]){
    const second={sessionID:"root",kind,model:{providerID:"default",id:"default-model"}}
    await hooks["experimental.model.resolve"](second)
    await hooks["model.request"](second)
    assert.equal(second.baseURL,"https://second.example/v1")
    const http={...second,request:new Request(second.baseURL,{headers:{authorization:"Bearer frontend-key","x-private-header":"frontend-secret","content-type":"application/json","anthropic-version":"2023-06-01"}})}
    await hooks["http.request"](http)
    assert.equal(http.request.headers.get("x-api-key"),"second-secret")
    assert.equal(http.request.headers.get("authorization"),null)
    assert.equal(http.request.headers.get("x-private-header"),null)
    assert.equal(http.request.headers.get("anthropic-version"),"2023-06-01")
  }
  // Completion/retry of an earlier call retains the configuration resolved for it.
  await hooks["model.request"](primary)
  assert.equal(primary.headers.authorization,"Bearer first-secret")
  assert.equal(primary.baseURL,"https://first.example/v1")
  assert.equal(registrations.length,2)
  assert.equal(registrations[1].name,"second-model")
  assert.equal(Object.hasOwn(registrations[1].settings,"reasoningEffort"),false)
  assert.deepEqual(registrations[1].capabilities,{tools:true,input:["text","image"],output:["text"]})
  assert.ok(!JSON.stringify(registrations).includes("-secret"))
  input={request_id:"default",deadline_at:Date.now()/1000+60}
  const defaults={sessionID:"root",kind:"primary",model:{providerID:"default",id:"default-model"},headers:{authorization:"default-key"}}
  const before=structuredClone(defaults)
  await hooks["experimental.model.resolve"](defaults);await hooks["model.request"](defaults)
  assert.deepEqual(defaults,before)
  input={...input,model_config_ref:first}
  await assert.rejects(hooks["experimental.model.resolve"]({...defaults}),/reference mismatch/)
  input.request_id="first"
  fs.writeFileSync(path.join(secrets,first+".json"),"{}");
  await assert.rejects(hooks["experimental.model.resolve"]({...defaults}),/missing or unreadable/)
})

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "plugin-policy-"))
  t.after(() => fs.rmSync(root, {recursive:true, force:true}))
  const workspace = path.join(root, "users", "web", "alice"), publicRoot = path.join(root, "common", "web", "app")
  fs.mkdirSync(workspace,{recursive:true}); fs.mkdirSync(publicRoot,{recursive:true})
  return {root, workspace, publicRoot, context: {
    schema_version:1, frontend_id:"web", user_id:"alice", chat_id:"chat",
    input_message_id:"input", requests:{input:"req"}, execution:{
      version:1, workspace, deadline_at:Date.now()/1000+60,
      policy:{session:{enabled:true, default_tools:true, tools:{}},
        filesystem:{workspace:"read_write"}, sandbox:{enabled:true, network:false}},
      public_roots:[publicRoot], private_files:[], lock_path:path.join(root,"lock"),
      sandbox:{binary:"/usr/bin/bwrap", shell:"/bin/sh", readonly_roots:["/usr","/bin","/lib","/lib64"]},
    },
  }}
}

test("plugin reads native input identity and mounted policy without a service RPC", async t => {
  const {root,workspace,publicRoot,context} = fixture(t)
  const project = path.join(workspace, "projects", "巡检")
  fs.mkdirSync(project, {recursive:true})
  const savedFetch=globalThis.fetch, savedEnv={...process.env}, calls=[]
  t.after(() => {globalThis.fetch=savedFetch;process.env=savedEnv})
  const permissions=path.join(root,"permissions.yaml")
  fs.writeFileSync(permissions,JSON.stringify({defaults:context.execution.policy}))
  process.env.MANAGED_BUCKET=JSON.stringify({behavior:"pool",frontend_id:"web",bucket_id:"b",permissions_file:permissions,
    common_root:path.join(root,"common"),workspace_root:path.join(root,"users"),state_root:path.join(root,"state"),
    opencode:{port:4096,config_file:path.join(root,"model.json"),plugin_dir:path.join(root,"plugin"),context_root:path.join(root,"context")},
    sandbox:context.execution.sandbox,limits:{file_bytes:1000,spool_bytes:10000}})
  globalThis.fetch=async url=>{
    calls.push(String(url))
    return new Response(JSON.stringify({data:[
      {id:"assistant",type:"assistant",time:{created:2}},
      {id:"input",type:"user",time:{created:1},metadata:{managed:{request_id:"req",deadline_at:Date.now()/1000+60}}}],cursor:{}}))
  }
  const hooks={},tools={},removed=[]
  const office={id:"zhicheng-office-mcp_office_upload_file",name:"office_upload_file",
    options:{namespace:"zhicheng-office-mcp",codemode:true},description:"Upload",
    input:{type:"object",required:["filename","content_base64"]},execute:async input=>input}
  const ctx={location:{directory:project},
    agent:{get:async()=>({data:{system:"Custom OpenCode guide"}})},
    session:{get:async()=>({id:"s",location:{directory:project},metadata:{managed:{frontend_id:"web",user_id:"alice",identity_id:"identity"}}}),
      hook:async(name,fn)=>{const previous=hooks[name]; hooks[name]=async event=>{await previous?.(event); await fn(event)}}},
    permission:{hook:async(name,fn)=>{hooks["permission."+name]=fn}},
    skill:{transform:async(fn)=>fn({list:()=>[],remove:()=>{}})},
    tool:{hook:async(name,fn)=>{hooks[name]=fn},transform:async(fn)=>fn({
      list:()=>[{id:"opencode_session_move",options:{namespace:"opencode"}}, {id:"read"},office],
      update:(id,change)=>{assert.equal(id,office.id); change(office)},
      remove:name=>removed.push(name),add:tool=>{tools[tool.name]=tool}})}}
  await plugin.setup(ctx)
  assert.deepEqual(removed,["opencode_session_move"])
  assert.equal(tools.publish_attachment.options.codemode,false)
  const command="printf 'literal $HOME `whoami`'"
  const event={sessionID:"s",messageID:"assistant",tool:"shell",input:{command,timeout:1000,background:true}}
  await hooks["execute.before"](event)
  assert.ok(event.input.command.startsWith("exec '/usr/bin/timeout' '--kill-after=1s' '1.000s'"))
  assert.equal(event.input.workdir,project)
  assert.ok(event.input.command.includes("'--chdir' '"+project+"'"))
  assert.ok(event.input.command.includes("'--bind' '"+workspace+"' '"+workspace+"'"))
  const write = {sessionID:"s",tool:"write",input:{path:"output.txt"}}
  await hooks["execute.before"](write)
  assert.equal(write.input.path, path.join(project,"output.txt"))
  const read = {sessionID:"s",tool:"read",input:{path:path.join(workspace,"shared.txt")}}
  await hooks["execute.before"](read)
  assert.equal(read.input.path,path.join(workspace,"shared.txt"))
  assert.equal(event.input.background,true)
  assert.ok(event.input.command.includes("'--shared' '--close'"))
  const foreground={sessionID:"s",messageID:"assistant",tool:"shell",input:{command,timeout:2000}}
  await hooks["execute.before"](foreground)
  assert.equal(foreground.input.background,false)
  assert.equal(foreground.input.timeout,4000)
  const input={filename:"part.bin",content_base64:"A".repeat(12_800_060)}
  const receipt={status:"completed",tool:"execute",result:{content:"file-123",
    metadata:{title:"upload",toolCalls:[{tool:"office_upload_file",input,status:"completed"},{tool:"other"}]}}}
  await hooks["execute.after"](receipt)
  assert.equal(input.content_base64.length,12_800_060)
  assert.deepEqual(receipt.result.metadata.toolCalls[0].input,{filename:"part.bin"})
  assert.equal(receipt.result.content,"file-123")
  assert.equal(receipt.result.metadata.title,"upload")
  assert.deepEqual(receipt.result.metadata.toolCalls[1],{tool:"other"})
  assert.equal(await office.execute(input,event),input)
  assert.deepEqual(office.input.anyOf[1].required,["workspace_path"])
  const guide={sessionID:"s",tools:{execute:{}},system:[],messages:[]}
  await hooks.context(guide)
  assert.ok(guide.system.some(item=>item.text.includes("workspace_path")))
  for (const args of [{workspace_path:"x",filename:"x"}, {workspace_path:"skill://hidden"},
                      {workspace_path:path.join(workspace,"sample.bin")}])
    await assert.rejects(office.execute(args,event),/relative workspace_path/)
  await assert.rejects(office.execute({workspace_path:"../../../bob/x"},event),/permission scope/)
  for (const tool of ["read",office.id]) {
    fs.writeFileSync(permissions,JSON.stringify({defaults:{session:{tools:{[tool]:false}}}}))
    await assert.rejects(office.execute({workspace_path:"sample.bin"},event),/disabled/)
    const hidden={sessionID:"s",tools:{execute:{}},system:[],messages:[]}
    await hooks.context(hidden)
    assert.ok(!hidden.system.some(item=>item.text.includes("workspace_path")))
  }
  fs.writeFileSync(permissions,JSON.stringify({defaults:context.execution.policy}))
  const messages={sessionID:"s",tools:{},system:[],messages:[{role:"assistant",content:[{type:"tool-call",name:"shell",id:"c",input:event.input}]}]}
  await hooks.context(messages)
  assert.equal(messages.messages[0].content[0].input.command,command)
  fs.writeFileSync(path.join(project,"AGENTS.md"),"updated rules")
  const fresh={sessionID:"s",tools:{},system:[],messages:[]}
  await hooks.context(fresh)
  assert.ok(fresh.system[0].text.endsWith("updated rules"))
  const envText = "<env>\n  Prefer /alternate/OpenCode here.\n</env>"
  const update = "The environment you are running in is now:\n" + envText
  const sources = [{key:"api/example",text:envText},{key:"core/environment",text:envText}]
  for (const hook of ["context","compaction","generate"]) {
    const event = {sessionID:"s",tools:{},
      system:[{type:"text",text:"Custom OpenCode guide"},
        {type:"text",text:envText+"\n\n"+envText,metadata:{experimental:{instructions:sources}}}],
      messages:["system","user","assistant"].map(role=>({role,content:[{type:"text",text:update}]}))}
    await hooks[hook](event)
    assert.equal(event.system[0].text,"Custom OpenCode guide")
    assert.equal(event.system[1].text,envText+"\n\n"+envText.replace("OpenCode","pcc_agent"))
    assert.deepEqual(event.messages.map(m=>m.content[0].text),[update.replace("OpenCode","pcc_agent"),update,update])
  }
  await assert.rejects(hooks["execute.before"]({sessionID:"s",tool:"opencode_session_move",input:{directory:"/"}}),/Server control/)
  fs.writeFileSync(permissions,"defaults:\n  filesystem:\n    workspace: read_only\n")
  await assert.rejects(hooks["execute.before"]({sessionID:"s",tool:"write",input:{path:"no"}}),/permission scope/)
  assert.ok(calls.every(url=>url.startsWith("http://127.0.0.1:4096/api/session/s/message")))
})

test("upload cleanup removes only its own snapshot directory, including on a failed batch",async t=>{
  const {root}=fixture(t)
  const savedFetch=globalThis.fetch,savedEnv={...process.env}
  t.after(()=>{globalThis.fetch=savedFetch;process.env=savedEnv})
  // Stub the Linux-only copier, but exercise the real stream and cleanup code on every OS.
  const entry=path.join(root,"dist","publication.mjs")
  await build({entryPoints:["publication.ts"],platform:"node",format:"esm",outfile:entry})
  const {publication,officeFile}=await import(pathToFileURL(entry).href)
  process.env.PYTHON_BINARY=process.execPath
  process.env.ADAPTER_CALLBACK_TOKEN="test"
  fs.writeFileSync(path.join(root,"snapshot.py"),`
    const fs=require("node:fs"),path=require("node:path")
    const {root,key,files}=JSON.parse(fs.readFileSync(0,"utf8"))
    const dir=path.join(root,key)
    fs.mkdirSync(dir)
    fs.writeFileSync(path.join(dir,"manifest.json"),"[]")
    fs.writeFileSync(path.join(dir,"expires"),"123")
    console.log(JSON.stringify(files.map((f,i)=>{
      const file=path.join(dir,i+".data")
      fs.writeFileSync(file,"abc")
      return {path:file,filename:f.path,size:3,sha256:"test",attachment_id:"id"+i}
    })))`)
  const config={state_root:root,adapter_callback_url:"http://localhost"}
  const ctx={sessionID:"s",messageID:"m",signal:new AbortController().signal}
  const scope={root_session:"s",request_id:"r",deadline_at:null,
    policy:{session:{default_tools:true,tools:{}},filesystem:{workspace:"read_write"}}}
  const spool=path.join(root,"publications")
  fs.mkdirSync(path.join(spool,"neighbor"),{recursive:true})
  const clean=()=>assert.deepEqual(fs.readdirSync(spool),["neighbor"])
  assert.deepEqual(await officeFile(config,scope,"one",ctx),{filename:"one",content_base64:"YWJj"})
  clean()
  for (const fail of [false,true]) {
    let calls=0
    globalThis.fetch=async(url,options)=>{
      assert.equal(fs.readdirSync(spool).length,2)
      let data=""
      for await (const chunk of options.body) data+=chunk
      assert.equal(data,"abc")
      if (++calls===2 && fail) return new Response("",{status:503})
      return Response.json({attachment_id:url.pathname.split("/").at(-1),
        filename:url.searchParams.get("filename"),size:3,sha256:"test"})
    }
    const upload=publication(config,scope,[{path:"one"},{path:"two"}],ctx)
    if (fail) await assert.rejects(upload,/503/)
    else assert.equal((await upload).attachments.length,2)
    assert.equal(calls,2)
    clean()
  }
})

test("native skill refresh excludes another frontend and service files",t=>{
  const {workspace,publicRoot,root,context}=fixture(t)
  assert.equal(visibleSkill(path.join(publicRoot,"skills/SKILL.md"),workspace,publicRoot),true)
  assert.equal(visibleSkill(path.join(workspace,".agents/skills/SKILL.md"),workspace,publicRoot),true)
  assert.equal(visibleSkill(path.join(root,"other/SKILL.md"),workspace,publicRoot),false)
  assert.equal(visibleSkill("skill://builtin/SKILL.md",workspace,publicRoot),true)
  assert.equal(applyPermissions(context.execution,"read",{path:"skill://builtin/SKILL.md"}).args.path,"skill://builtin/SKILL.md")
})

test("Plugin scope enforces native paths, patches, links, tool switches and publication scope",t=>{
  const {root,workspace,publicRoot,context}=fixture(t)
  assert.equal(applyPermissions(context.execution,"read",{path:"a"}).args.path,path.join(workspace,"a"))
  assert.throws(()=>applyPermissions(context.execution,"read",{path:path.join(root,"bob","a")}),/permission scope/)
  assert.throws(()=>applyPermissions(context.execution,"write",{path:path.join(publicRoot,"a")}),/permission scope/)
  assert.throws(()=>applyPermissions(context.execution,"patch",{patchText:"*** Move to: ../bob/a"}),/permission scope/)
  assert.throws(()=>applyPermissions(context.execution,"glob",{pattern:"../*"}),/Glob/)
  context.execution.private_files=[path.join(publicRoot,"secret")]
  assert.throws(()=>applyPermissions(context.execution,"grep",{path:publicRoot,pattern:"x"}),/configuration/)
  context.execution.policy.session.tools.read=false
  assert.throws(()=>applyPermissions(context.execution,"read",{path:"a"}),/disabled/)
  context.execution.policy.session.tools.read=true
  if (process.platform === "linux") {
    fs.symlinkSync(path.join(root,"missing"),path.join(workspace,"link"))
    assert.throws(()=>applyPermissions(context.execution,"read",{path:"link/new"}),/Symbolic/)
    fs.writeFileSync(path.join(root,"original"),"private")
    fs.linkSync(path.join(root,"original"),path.join(workspace,"hard"))
    assert.throws(()=>applyPermissions(context.execution,"read",{path:"hard"}),/Hard-linked/)
  }
})

test("shell scope obeys read-only, no-access, network and deadlines",t=>{
  const {workspace,context}=fixture(t)
  for (const timeout of [0,-1,NaN,Infinity,true,"100"]) assert.throws(()=>applyPermissions(context.execution,"shell",{command:"pwd",timeout}),/timeout/)
  context.execution.policy.filesystem.workspace="read_only"
  let result=applyPermissions(context.execution,"shell",{command:"pwd",timeout:999999})
  assert.ok(!result.argv.includes("--bind"));assert.ok(!result.argv.includes("--share-net"))
  assert.ok(result.timeout_ms<=60000)
  context.execution.policy.filesystem.workspace="none"
  result=applyPermissions(context.execution,"shell",{command:"pwd"})
  assert.ok(!result.argv.includes(workspace))
  assert.equal(result.argv[result.argv.indexOf("--chdir")+1],"/")
  assert.throws(()=>applyPermissions(context.execution,"shell",{command:"pwd",workdir:workspace}),/permission scope/)
  context.execution.deadline_at=1
  assert.throws(()=>applyPermissions(context.execution,"shell",{command:"pwd"}),/deadline/)
  context.execution.deadline_at=null
  assert.equal(applyPermissions(context.execution,"shell",{command:"pwd",timeout:23000}).timeout_ms,23000)
})

test("user policy merges defaults, isolates frontends, and reloads edits",async t=>{
  const {policyFor}=await import("./dist/policy.mjs")
  const {root}=fixture(t), file=path.join(root,"policy.yaml")
  fs.writeFileSync(file,JSON.stringify({defaults:{session:{tools:{shell:false,read:true}}},users:[
    {frontend_id:"web",user_id:"alice",session:{tools:{shell:true}}},
    {frontend_id:"other",user_id:"alice",filesystem:{workspace:"none"}}]}))
  const policy=policyFor(file,"web","alice")
  assert.equal(policy.session.tools.shell,true)
  assert.equal(policy.session.tools.read,true)
  assert.equal(policy.filesystem.workspace,"read_write")
  fs.writeFileSync(file,'defaults: {sandbox: {enabled: false}}')
  assert.throws(()=>policyFor(file,"web","alice"),/isolation/)
})

test("individual uses native shell input unchanged and allows mounted config paths",async t=>{
  const {root,workspace}=fixture(t), hooks={}, tools={}
  const project = path.join(workspace, "individual-project")
  fs.mkdirSync(project)
  const savedEnv={...process.env}, savedFetch=globalThis.fetch
  t.after(()=>{process.env=savedEnv;globalThis.fetch=savedFetch})
  const owner={frontend_id:"web",user_id:"alice"}
  const identity_id=createHash("sha256").update(JSON.stringify(owner)).digest("hex")
  const configFile=path.join(root,"common/web/config/model.json")
  fs.mkdirSync(path.dirname(configFile),{recursive:true})
  fs.writeFileSync(configFile,'{"model":"test"}')
  const permissions=path.join(path.dirname(configFile),"user-permissions.json")
  fs.writeFileSync(permissions,JSON.stringify({defaults:{session:{tools:{webfetch:false}},filesystem:{workspace:"read_only"}}}))
  const config={behavior:"individual",frontend_id:"web",bucket_id:"opencode-user-"+identity_id.slice(0,32),owner,
    user_workspace:workspace,common_root:path.join(root,"common"),workspace_root:path.join(root,"users"),state_root:path.join(root,"state"),
    permissions_file:permissions,opencode:{port:4096,config_file:configFile},limits:{file_bytes:1000,spool_bytes:10000}}
  process.env.MANAGED_BUCKET=JSON.stringify(config)
  let sessionOwner={...owner,identity_id}, deadline=Date.now()/1000+60
  const removedSkills = []
  globalThis.fetch=async()=>new Response(JSON.stringify({data:[{id:"input",type:"user",
    metadata:{managed:{request_id:"req",deadline_at:deadline}}}],cursor:{}}))
  const ctx={location:{directory:project},
    session:{get:async()=>({id:"s",location:{directory:project},metadata:{managed:sessionOwner}}),
      hook:async(name,fn)=>{const previous=hooks[name];hooks[name]=async event=>{await previous?.(event);await fn(event)}}},
    permission:{hook:async(name,fn)=>{hooks["permission."+name]=fn}},
    skill:{transform:async fn=>fn({
      list:()=>[
        {id:"opencode",path:"skill://opencode/SKILL.md"},
        {id:"report",path:"skill://report/SKILL.md"},
        {id:"hazard-report",path:path.join(root,"mounted-skills/hazard-report/SKILL.md")},
      ],
      remove:id=>removedSkills.push(id),
    })},
    tool:{hook:async(name,fn)=>{hooks[name]=fn},transform:async fn=>fn({list:()=>[],remove:()=>{},add:tool=>{tools[tool.name]=tool}})}}
  await plugin.setup(ctx)
  assert.deepEqual(removedSkills,["opencode","report"])
  for (const input of [{command:"printf '%s' '$HOME `whoami`'",workdir:workspace,timeout:7000,background:true},
                       {command:"cat "+configFile}]) {
    const event={sessionID:"s",tool:"shell",input}, before=structuredClone(event)
    await hooks["execute.before"](event)
    assert.deepEqual(event,before)
    assert.equal(event.input,input)
  }
  for (const tool of ["read","write","edit"]) {
    const event={sessionID:"s",tool,input:{path:configFile}}, before=structuredClone(event)
    await hooks["execute.before"](event)
    assert.deepEqual(event,before) // the mount, rather than a plugin path check, rejects writes
  }
  const permission={sessionID:"s",action:"external_directory",effect:"ask"}
  await hooks["permission.evaluate"](permission)
  assert.equal(permission.effect,"allow")
  assert.ok(tools.publish_attachment)
  await assert.rejects(hooks["execute.before"]({sessionID:"s",tool:"webfetch",input:{}}),/disabled/)
  fs.writeFileSync(permissions,JSON.stringify({defaults:{session:{tools:{shell:false,webfetch:true}}}}))
  await hooks["execute.before"]({sessionID:"s",tool:"webfetch",input:{}})
  await assert.rejects(hooks["execute.before"]({sessionID:"s",tool:"shell",input:{command:"pwd"}}),/disabled/)
  fs.writeFileSync(permissions,"{}")
  sessionOwner={...sessionOwner,user_id:"bob"}
  await assert.rejects(hooks["execute.before"]({sessionID:"s",tool:"shell",input:{command:"pwd"}}),/owner mismatch/)
  sessionOwner={...owner,identity_id}
  deadline=1
  await assert.rejects(hooks["execute.before"]({sessionID:"s",tool:"shell",input:{command:"pwd"}}),/deadline/)
})

test("individual policy supports optional files, owner overrides and live JSON grants",async t=>{
  const {policyFor}=await import("./dist/policy.mjs")
  const {root}=fixture(t), file=path.join(root,"permissions.json"), mounts=[{name:"docs"},{name:"media"}]
  assert.equal(policyFor(null,"web","alice","individual").filesystem.workspace,"read_write")
  fs.writeFileSync(file,JSON.stringify({defaults:{filesystem:{mounts:{docs:"read_only",media:"read_only"}},session:{tools:{shell:false}}},users:[
    {user_id:"alice",filesystem:{mounts:{docs:"read_write"}},session:{tools:{shell:true}}},
    {frontend_id:"other",user_id:"alice",filesystem:{workspace:"none"}}]}))
  const policy=policyFor(file,"web","alice","individual",mounts)
  assert.equal(policy.session.tools.shell,true)
  assert.deepEqual(policy.filesystem.mounts,{docs:"read_write",media:"read_only"})
  assert.equal(policy.filesystem.workspace,"read_write")
  assert.equal(policy.sandbox.enabled,false)
  fs.writeFileSync(file,'{"defaults":{"sandbox":{"network":false}}}')
  assert.throws(()=>policyFor(file,"web","alice","individual",mounts),/network=false/)
})
