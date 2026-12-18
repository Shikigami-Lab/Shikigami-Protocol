'use strict';
// Flexible appendages. Each joint follows the previous one with mass and
// damping. Interpolate transforms across the curved rest spine (linear blend
// skinning), rather than rotating the entire silhouette about one point.
(function(exports) {
  class Chain {
    constructor(points) {
      if (!Array.isArray(points) || points.length < 3 || points.length > 32 ||
          points.some(p => !Array.isArray(p) || p.length !== 2 || p.some(n => !Number.isFinite(n) || Math.abs(n)>32768))) {
        throw new Error('Invalid spine');
      }
      this.rest = points;
      this.bones = points.map(([x,y]) => ({x,y,a:0,v:0,c:1,s:0}));
    }
    reset() {
      this.bones.forEach((b,i)=>Object.assign(b,{x:this.rest[i][0],y:this.rest[i][1],a:0,v:0,c:1,s:0}));
    }
    step(dt, drive) {
      const bs=this.bones, r=this.rest;
      dt=Math.max(0,Math.min(.08,dt));
      const n=Math.ceil(dt*120), h=dt/n;
      drive=Math.min(.18,Math.max(-.18,drive));
      for(let pass=0;pass<n;pass++) {
        for(let i=bs.length-1;i>0;i--) {
          const b=bs[i], u=i/(bs.length-1);
          const target=i===1 ? drive : bs[i-1].a * .98;
          const w=30-11*u;
          b.v+=(w*w*(target-b.a)-1.42*w*b.v)*h;
          b.a+=b.v*h;
          b.c=Math.cos(b.a); b.s=Math.sin(b.a);
        }
      }
      for(let i=1;i<bs.length;i++) {
        const a=bs[i-1], b=bs[i], dx=r[i][0]-r[i-1][0], dy=r[i][1]-r[i-1][1];
        b.x=a.x+a.c*dx-a.s*dy;
        b.y=a.y+a.s*dx+a.c*dy;
      }
    }
    bind(x,y,radius) {
      const d=this.rest.map(([a,b])=>(x-a)**2+(y-b)**2);
      const min=Math.min(...d);
      const weights=d.map(q=>Math.exp((min-q)/(2*radius**2)));
      const sum=weights.reduce((a,b)=>a+b,0);
      return weights.map((v,i)=>[i,v/sum]).filter(entry=>entry[1]>1e-6);
    }
    project(x,y,weights,out,k) {
      let X=x,Y=y;
      for (const [i,w] of weights) {
        const b=this.bones[i], [a,h]=this.rest[i],dx=x-a,dy=y-h;
        X+=w*(b.x-a+(b.c-1)*dx-b.s*dy);
        Y+=w*(b.y-h+b.s*dx+(b.c-1)*dy);
      }
      out[k]=X; out[k+1]=Y;
    }
  }

  // A flexible ear is attached along a seam. Keep the proximal band rigid
  // in head space, then bend the centre line along a constant-curvature
  // arc. Rotating each cross-section by its local tangent preserves width.
  class EarBend {
    constructor(root,tip) {
      const dx=tip[0]-root[0],dy=tip[1]-root[1];
      this.length=Math.hypot(dx,dy);
      if(!Number.isFinite(this.length)||this.length<1e-6)throw Error('Invalid ear axis');
      this.root=root;
      this.ux=dx/this.length;this.uy=dy/this.length;
      this.reset();
    }
    reset(){this.angle=0}
    step(_dt,drive) {
      this.angle=Number.isFinite(drive)?Math.max(-.52,Math.min(.52,drive*1.65)):0;
    }
    bind(x,y) {
      const dx=x-this.root[0],dy=y-this.root[1];
      const along=dx*this.ux+dy*this.uy;
      return [Math.max(0,along-this.length*.32),dy*this.ux-dx*this.uy];
    }
    project(x,y,[s,lateral],out,k) {
      const angle=this.angle*s/(this.length*.68);
      if(Math.abs(angle)<1e-6){out[k]=x;out[k+1]=y;return}
      const sin=Math.sin(angle),cos=Math.cos(angle);
      const forward=s*(sin/angle-1)-lateral*sin;
      const across=s*(1-cos)/angle+lateral*(cos-1);
      out[k]=x+forward*this.ux-across*this.uy;
      out[k+1]=y+forward*this.uy+across*this.ux;
    }
  }

  function makeEar(image,box,root,tip) {
    if(Math.hypot(tip[0]-root[0],tip[1]-root[1])<1e-6)return null;
    return surface(image,box,new EarBend(root,tip),0,4);
  }

  // Draw a skinned mesh into its own transparent surface; all texture
  // coordinates and pivots are supplied by the model, not the application.
  function makeMesh(image,box,spine,radius=64) {
    return surface(image,box,new Chain(spine),radius,2.2);
  }
  function surface(image,box,chain,radius,density) {
    const {x,y,w,h}=box, margin=Math.max(w,h)*.32, n=32;
    const canvas=document.createElement('canvas');
    const gl=canvas.getContext('webgl',{alpha:true,premultipliedAlpha:true,antialias:true,preserveDrawingBuffer:true});
    if(!gl) return null;
    const res=Math.min(density,1400/(Math.max(w,h)+margin*2));
    canvas.width=Math.ceil((w+margin*2)*res);
    canvas.height=Math.ceil((h+margin*2)*res);
    gl.viewport(0,0,canvas.width,canvas.height);
    const program=gl.createProgram();
    function shader(type,source){
      const sh=gl.createShader(type);
      gl.shaderSource(sh,source);gl.compileShader(sh);
      if(!gl.getShaderParameter(sh,gl.COMPILE_STATUS))throw Error('Mesh shader unavailable');
      gl.attachShader(program,sh);gl.deleteShader(sh);
    }
    shader(gl.VERTEX_SHADER,'attribute vec2 pos,uv;uniform vec4 frame;varying vec2 v;void main(){v=uv;vec2 p=(pos-frame.xy)/frame.zw;gl_Position=vec4(2.*p.x-1.,1.-2.*p.y,0.,1.);}');
    shader(gl.FRAGMENT_SHADER,'precision mediump float;uniform sampler2D tex;varying vec2 v;void main(){gl_FragColor=texture2D(tex,v);}');
    gl.linkProgram(program);
    if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw Error('Cannot initialize skin');
    gl.useProgram(program);
    gl.uniform4f(gl.getUniformLocation(program,'frame'),x-margin,y-margin,w+2*margin,h+2*margin);
    const vertices=[],uv=[],ids=[];
    for(let j=0;j<=n;j++) for(let i=0;i<=n;i++){
      const X=x+w*i/n,Y=y+h*j/n;
      vertices.push([X,Y,chain.bind(X,Y,Math.max(1,Math.min(4096,Number(radius)||64)))]);
      uv.push(i/n,j/n);
      if(j<n && i<n){const a=j*(n+1)+i;ids.push(a,a+1,a+n+1,a+n+1,a+1,a+n+2)}
    }
    const pos=new Float32Array(uv.length);
    function attrib(name,data,usage){
      gl.bindBuffer(gl.ARRAY_BUFFER,gl.createBuffer());gl.bufferData(gl.ARRAY_BUFFER,data,usage);
      const i=gl.getAttribLocation(program,name);gl.enableVertexAttribArray(i);
      gl.vertexAttribPointer(i,2,gl.FLOAT,false,0,0);
    }
    attrib('uv',new Float32Array(uv),gl.STATIC_DRAW);attrib('pos',pos,gl.DYNAMIC_DRAW);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,gl.createBuffer());
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,new Uint16Array(ids),gl.STATIC_DRAW);
    gl.bindTexture(gl.TEXTURE_2D,gl.createTexture());
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL,true);
    gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,image);
    for(const axis of [gl.TEXTURE_WRAP_S,gl.TEXTURE_WRAP_T])gl.texParameteri(gl.TEXTURE_2D,axis,gl.CLAMP_TO_EDGE);
    for(const filter of [gl.TEXTURE_MIN_FILTER,gl.TEXTURE_MAG_FILTER])gl.texParameteri(gl.TEXTURE_2D,filter,gl.LINEAR);
    return {chain,canvas,draw(ctx,dt,drive){
      if(gl.isContextLost()) { ctx.drawImage(image,x,y,w,h);return; }
      chain.step(dt,drive);
      for(let k=0;k<vertices.length;k++){
        const [a,b,weights]=vertices[k];chain.project(a,b,weights,pos,k*2);
      }
      gl.clear(gl.COLOR_BUFFER_BIT);gl.bufferSubData(gl.ARRAY_BUFFER,0,pos);
      gl.drawElements(gl.TRIANGLES,ids.length,gl.UNSIGNED_SHORT,0);
      ctx.drawImage(canvas,x-margin,y-margin,w+margin*2,h+margin*2);
    },destroy(){gl.getExtension('WEBGL_lose_context')?.loseContext()}};
  }
  Object.assign(exports,{Chain,makeMesh,EarBend,makeEar});
})(typeof module==='object'?module.exports:(window.PetChain={}));
