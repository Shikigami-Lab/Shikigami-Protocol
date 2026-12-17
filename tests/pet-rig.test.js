'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {Chain}=require('../desktop-pet/chain');
const {sample,camera,spring}=require('../desktop-pet/rig');
test('chain fixes root, preserves link lengths and delays tip response',()=>{
 const points=[[0,0],[30,0],[60,0],[90,-10],[100,-30],[100,-65]];
 const chain=new Chain(points);
 chain.step(.025,.1);
 assert.equal(chain.bones[0].a,0);
 assert(chain.bones[1].a>chain.bones[4].a);
 assert.equal(chain.bones[5].a,0);
 for(let i=0;i<90;i++)chain.step(.016,.12);
 assert(chain.bones[5].a>.08);
 for(let i=1;i<points.length;i++){
  const prev=chain.bones[i-1],b=chain.bones[i];
  assert(Math.abs(Math.hypot(b.x-prev.x,b.y-prev.y)-Math.hypot(points[i][0]-points[i-1][0],points[i][1]-points[i-1][1]))<1e-6);
 }
 const w=chain.bind(98,-58,22),out=[];
 chain.project(98,-58,w,out,0);
 assert(Math.abs(out[1]+58)>1);
 chain.reset();chain.project(98,-58,w,out,0);assert.deepEqual(out,[98,-58]);
 assert.throws(()=>new Chain([[0,0],[1,1],[NaN,3]]));
});
test('custom assignments merge layers and ignore missing names',()=>{
 const m={expressions:['smile','frown'],manifest:{expressions:{smile:{tilt:2},frown:{tilt:-2}},emotionMap:{joy:'smile'},motions:{read:{nod:.5}}}};
 const s={actions:{working:'read'},expressions:{happy:'smile'}};
 const state={layers:[{emotion:'happy',intensity:1},{emotion:'joy',intensity:.5},{emotion:'frown',intensity:.5}],activity:'working'};
 let r=sample(m,s,state);
 assert.deepEqual(r.expressions,[{name:'smile',weight:.75},{name:'frown',weight:.25}]);
 assert.equal(r.effects.tilt,1);assert.equal(r.effects.nod,.5);
 assert.equal(sample(m,s,{...state,layers:[{emotion:'unknown',intensity:1}]}).expressions.length,0);
});
test('camera bounds and damped response remain finite',()=>{
 let m={width:200,height:300,cameras:{bust:{x:80,y:62,width:160,height:122}}};
 assert.equal(camera(m,'bust').width,160);assert.equal(camera(m,'full').height,300);
 const tick=spring();let p;
 for(let i=0;i<150;i++)p=tick(1,.06,35);
 assert(Math.abs(1-p)<1e-6);
});
