"use strict";
const $ = id => document.getElementById(id);
const captions = {
    pending: "待审批", approved: "已批准，等待领取", offered: "凭据换发中",
    received: "同步业务网中", active: "已授权业务网", rejected: "已拒绝",
    expired: "已过期", review: "需人工检查"
};
const fmt = (n, year=false) => new Date(n*1000).toLocaleString("zh-CN",{
    year:year?"numeric":undefined,month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false
});
const native = new URL(location.href);
native.port = document.body.dataset.console;
native.pathname = "/";
native.search = "";
document.querySelectorAll(".web").forEach(e=>e.href=native.href);

let data=[],pending=true,busy=false,dialogOpen=false,paused=false,actionError="";
const pair = code => code.slice(0,4)+" "+code.slice(4);
function msg(text="") {
    $("notice").textContent=text;
    $("notice").hidden=!text;
}
function el(tag,text,klass) {
    const n=document.createElement(tag);
    if(text)n.textContent=text;
    if(klass)n.className=klass;
    return n;
}
function render() {
    const n=data.filter(d=>d.state==="pending").length;
    $("count").textContent=n;
    $("pending").setAttribute("aria-pressed",pending);
    $("all").setAttribute("aria-pressed",!pending);
    const term=$("query").value.replaceAll(" ","").toLowerCase();
    const view=data.filter(d=>(!pending||d.state==="pending")&&
        (d.name+" "+d.label+" "+d.code+" "+d.platform).replaceAll(" ","").toLowerCase().includes(term));
    const body=$("rows");
    body.replaceChildren();
    $("empty").hidden=!!view.length;
    document.querySelector(".scroll").hidden=!view.length;
    $("emptytitle").textContent=term?"没有匹配的设备":pending?"没有待审批的设备":"暂无申请记录";
    $("emptytext").textContent=term?"请尝试其他设备名或核对码。":"将通用包发给新用户，设备提交申请后会出现在这里。";
    view.forEach(row=>{
        const tr=el("tr"),cell=el("td"),device=el("div",null,"device"),icon=el("div",null,"mini");
        icon.innerHTML='<svg aria-hidden="true"><use href="#pc"/></svg>';
        const info=el("div");
        info.append(el("strong",row.label),el("div",row.platform+" · "+row.name,"meta"));
        device.append(icon,info);
        cell.append(device);
        const code=el("td",pair(row.code),"pair");
        const date=el("td",fmt(row.created));
        if(row.state==="pending")date.append(el("div",fmt(row.expires)+" 到期","meta"));
        const state=el("td");
        state.append(el("span",captions[row.state]||row.state,"status "+row.state));
        const actions=el("td");
        if(row.state==="pending") {
            const deny=el("button","拒绝","danger"), allow=el("button","批准入网","btn");
            deny.disabled=allow.disabled=paused;
            deny.onclick=()=>decide(row,false);
            allow.onclick=()=>decide(row,true);
            const group=el("div",null,"actions");
            group.append(deny,allow);
            actions.append(group);
        }else actions.textContent="—";
        tr.append(cell,code,date,state,actions);
        body.append(tr);
    });
}
async function api(path,value) {
    const r=await fetch("/api/"+path,{
        method:value?"POST":"GET",cache:"no-store",credentials:"same-origin",
        headers:{"Content-Type":"application/json","X-ET-Control":"desk"},
        body:value?JSON.stringify(value):undefined
    });
    if(r.status===401) {
        $("login").hidden=false;
        $("workspace").hidden=true;
        actionError="";data=[];render();
        throw new Error("请登录网络控制台后返回本页。");
    }
    const obj=await r.json();
    if(!r.ok)throw new Error(obj.message||"操作未成功，请刷新后核对。");
    return obj;
}
async function refresh() {
    if(busy||dialogOpen)return;
    busy=true;
    try {
        const obj=await api("requests");
        $("workspace").hidden=false;
        $("login").hidden=true;
        $("sync").textContent="上次更新 "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
        $("expiry").textContent=obj.paused?"接入凭据正在恢复，暂时无法下载或申请。":obj.host+" · 初始凭据有效至 "+fmt(obj.expires,true);
        $("digest").textContent="SHA-256 "+obj.sha256;
        $("download").hidden=obj.paused||obj.expires<=obj.now;
        paused=!!obj.paused;
        $("rotateBtn").disabled=paused;
        data=obj.rows;render();msg(actionError);
    } catch(e) {
        $("sync").textContent=$("login").hidden?"刷新失败":"等待登录";
        if($("login").hidden)msg(e.message);else msg();
    }finally{busy=false}
}
function confirmAction(title,hint,code,action,danger=false) {
    if(busy||dialogOpen)return Promise.resolve(false);
    $("question").textContent=title;
    $("hint").textContent=hint;
    $("pair").textContent=code;
    $("accept").textContent=action;
    $("accept").classList.toggle("danger",danger);
    dialogOpen=true;
    const dialog=$("confirm");
    dialog.returnValue="cancel";dialog.showModal();
    return new Promise(resolve=>dialog.onclose=()=>{
        dialogOpen=false; resolve(dialog.returnValue==="ok");
    });
}
async function post(path,body) {
    busy=true;actionError="";
    try {await api(path,body);}
    catch(e){busy=false;actionError=e.message;msg(actionError);return}
    busy=false;await refresh();
}
async function decide(row,approved) {
    if(!await confirmAction(approved?"批准加入业务网？":"拒绝此申请？",
        approved?"请向申请人核对设备「"+row.label+"」上显示的号码。确认后将签发独立凭据并授权业务网。":"设备「"+row.label+"」将无法领取凭据。",
        pair(row.code),approved?"核对无误，批准":"确认拒绝",!approved))return;
    await post("decision",{id:row.id,code:row.code,action:approved?"approve":"reject"});
}
$("rotateBtn").onclick=async()=>{
    if(await confirmAction("更换通用接入凭据？","旧包和未完成的申请将失效。已完成接入的设备继续使用各自的独立凭据。请重新下载并分发通用包。","","确认更换",true))
        await post("rotate",{confirm:"rotate"});
};
$("query").addEventListener("input",render);
$("pending").onclick=()=>{pending=true;render()};
$("all").onclick=()=>{pending=false;render()};
$("refresh").onclick=()=>{actionError="";refresh()};
document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh()});
setInterval(()=>{if(!document.hidden)refresh()},5000);
refresh();
