/* 仅在没有可用的本地封面时，按故事绘制离线风景。输入不作为 SVG 文本或属性。 */
'use strict';
window.storyLandscape = (() => {
  // 天顶、地平线、远景、中景、前景、光源
  const palettes = [
    ['#091b3a','#eeb497','#886790','#414371','#101c37','#ffecd5'],
    ['#411f30','#ffc076','#ca6349','#793b3c','#281d2c','#fff1c4'],
    ['#165979','#ffdfa8','#76a7a8','#29627a','#0c2841','#fffad9'],
    ['#142342','#82d8cd','#5288a0','#304964','#101d35','#ddfff5'],
    ['#134649','#ffdf90','#7da078','#28655b','#0d3235','#fff8c8'],
    ['#44284c','#ffb39f','#aa6790','#623e6e','#241e3d','#ffeccf'],
    ['#164565','#c1e8ff','#83a3c2','#425979','#162a42','#fff8ef'],
    ['#5a3340','#ffe2a1','#c18767','#86514d','#301e2b','#fffcce'],
  ];
  let serial = 0;

  return function storyLandscape(book) {
    let seed = 41;
    for (const c of String(book.id || book.key)) seed = (Math.imul(seed, 31) + c.codePointAt(0)) >>> 0;
    const rand = n => {
      seed = (Math.imul(1664525, seed) + 1013904223) >>> 0;
      return Math.floor(seed / 4294967296 * n);
    };
    const theme = [/星|宇宙/, /时间|钢|工厂/, /海|航|船/, /月|湖|水上/, /丛林|酸橙|绿野/, /花|梦/, /雪|冰|冻/, /荒|尘|沙/]
      .findIndex(pattern => pattern.test(book.title));
    const kind = theme < 0 ? rand(palettes.length) : theme;
    const [sky, glow, mist, hill, ink, light] = palettes[kind];
    const uid = 'ts-poster-' + (++serial);
    const night = [0, 3, 5].includes(kind);
    const water = [2, 3, 5].includes(kind);
    const x = 550 + rand(108);
    const y = 186 + rand(45);
    const out = [];
    const path = (d, fill, opacity = 1) => out.push('<path fill="' + fill + '" opacity="' + opacity + '" d="' + d + '"/>');
    const rect = (l, t, w, h) => 'M' + l + ' ' + t + 'h' + w + 'v' + h + 'h-' + w + 'z';
    const circle = (cx, cy, r, fill) => out.push('<circle cx="' + cx + '" cy="' + cy + '" r="' + r + '" fill="' + fill + '"/>');
    const gradient = (id, a, b) => '<linearGradient id="' + uid + id + '" x2="0" y2="1"><stop stop-color="' + a +
      '"/><stop offset="1" stop-color="' + b + '"/></linearGradient>';
    const paint = id => 'url(#' + uid + id + ')';
    out.push('<svg viewBox="0 0 1000 500" preserveAspectRatio="xMidYMid slice" focusable="false" xmlns="http://www.w3.org/2000/svg"><defs>',
      gradient('sky', sky, glow), gradient('ridge', hill, mist), gradient('lake', mist, ink),
      '<radialGradient id="' + uid + 'halo"><stop stop-color="' + light + '" stop-opacity=".54"/><stop offset="1" stop-color="' +
      glow + '" stop-opacity="0"/></radialGradient></defs>');
    path(rect(0, 0, 1000, 340), paint('sky'));
    circle(x, y, 219, paint('halo'));
    if (night) {
      let stars = '';
      for (let i = 0; i < 157; i++) {
        const a = rand(1000), b = rand(205);
        stars += i % 14 ? rect(a, b, 1 + rand(2), 1) : 'M' + a + ' ' + b + 'l1 4 3 1-3 1-1 4-1-4-3-1 3-1z';
      }
      path(stars, light, .85);
    }
    if (kind === 0) {
      path('M460 204L760 32 464 205Z M508 169L680 70 507 168Z M770 163L945 65 774 163Z', light, .7);
      circle(463, 204, 2, light);
    } else {
      circle(x, y, night ? 36 : 54, light);
    }
    let ribbons = '';
    for (let i = 0; i < 23; i++) {
      const l = rand(1000), t = 100 + rand(139), w = 14 + rand(161);
      ribbons += 'M' + l + ' ' + t + 'l' + w + ' -3 -' + rand(w) + ' -2z';
    }
    path(ribbons, light, .28);

    // 分层山脊，前景的剪影在小卡片上也能辨认。
    function ridge(base, height, color, slope, opacity = 1) {
      let d = 'M0 500';
      for (let i = 0; i <= 100; i++) {
        const v = (Math.cos(i / 4.6 + slope) + Math.sin(i / 7.2 + slope)) / 4;
        d += 'L' + (i * 10) + ' ' + Math.round(base - height * (.5 + v) + rand(10));
      }
      path(d + 'V500Z', color, opacity);
    }
    ridge(302, 89, mist, rand(10), .58);
    ridge(318, 76, paint('ridge'), rand(10));
    if (kind === 6) {
      path('M331 364L505 250 542 256 683 123 730 174 751 162 844 253 903 214 1000 285V500H331Z', hill);
      path('M505 250L542 256 683 123 615 231 626 181 579 259 530 268 480 291ZM683 123L730 174 751 162 834 244 751 190 717 216 733 186Z', light, .86);
    }
    if (kind === 1 || kind === 7) {
      let blocks = '', lamps = '';
      for (let i = 0; i < 55; i++) {
        const a = i * 19, b = 222 + rand(83), w = 12 + rand(28);
        blocks += rect(a,b,w,120) + rect(a+3,b-7,8,7);
        if (i % 2 === 0) lamps += rect(a+2,b+10,2+rand(6),2);
      }
      path(blocks, hill, .7);
      path(lamps, light);
    }
    if (water) {
      path(rect(0,310,1000,190), paint('lake'));
      let ripples = '';
      for (let i = 0; i < 100; i++) {
        const t = rand(172);
        ripples += rect(x + rand(108+t) - 66 - (t>>1), 311+t, 4+rand(38), 1+rand(2));
      }
      path(ripples, light, .49);
      path('M0 335L295 294 339 322 463 340 198 350 0 371ZM1000 275L905 306 873 335 709 357 817 370 1000 365Z', hill);
    } else {
      ridge(388, 83, hill, rand(10));
    }
    if (kind === 0) {
      path('M0 500V435L397 394 465 361 526 364 647 312 734 308 795 315 861 332 1000 295V500Z', ink);
      path('M645 316V272H664V250A47 47 0 0 1 758 250V272H779V322Z M673 227L618 173 628 162 690 215Z', ink);
      path('M671 238Q688 202 725 208Q692 207 680 238Z M648 277H766V279H648Z M693 289H699V295H693Z M703 289H709V295H703Z', light, .8);
      path('M807 321L814 134 819 321ZM796 228H830V231H796ZM802 201H825V203H802ZM815 205L868 351 815 214 770 317Z', ink);
      circle(814, 143, 2.5, '#ff9474');
    } else if (kind === 2) {
      path('M655 395L743 353 760 326 814 311 840 315 929 276 1000 284V500H884Z M756 345L770 198H793L806 344Z M758 201H804V193H758Z M763 175L781 158 799 175Z M780 163V135H782V163ZM766 194V173H770V194ZM792 194V173H796V194Z', ink);
      path('M770 177L419 128 457 182 790 187Z', light, .22);
      path('M768 223L795 214 796 234 766 245ZM763 270L798 256 799 276 761 291Z', mist);
      path(rect(772,177,18,14),light);
    } else if (kind === 1 || kind === 7 || kind === 4) {
      let bridge = 'M0 287H1000V298H0Z';
      for (let i = 0; i < 10; i++) bridge += 'M' + (i * 108) + ' 298h108v106h-8v-39q-46-107-92 0v39h-8Z';
      path(bridge, hill);
      path('M438 281H694L706 287H438Z M541 278H680V271H541Z', ink);
      if (kind === 1) {
        path('M703 408V228H743V211H751V106H761V203H779V165H795V257H811V360H850V378Z M830 316V159H839V316Z M852 311V138H864V311Z M697 207H790V211H697Z M755 117L696 205 754 126Z', ink);
        path(rect(753, 116, 6, 4)+rect(854, 147, 8, 3)+rect(720, 237, 13, 3)+rect(720, 246, 4, 3),light);
      }
    }
    ridge(495, 105, ink, rand(10));
    if (![0,1,2].includes(kind)) {
      let trees = '';
      for (let i=0; i<48; i++) {
        const a = i < 14 ? rand(335) : 695 + rand(320);
        const height = Math.round((a > 685 ? (a-685)*.67 : 103) + rand(94));
        const top = 462-height;
        trees += rect(a-2,top,4,height);
        for (let k=1; k<6; k++) {
          const width = Math.round(height * (.037+k*.021));
          trees += 'M'+a+' '+(top+Math.round((k-1)*height/7))+'l'+width+' '+Math.round(height*.29)+'q-'+width+' -12 -'+(2*width)+' 0Z';
        }
      }
      path(trees,ink);
    }
    if (!night) {
      let birds = '';
      for (let i=0;i<5;i++) {
        const a = 650 + rand(130), t = 131 + rand(94);
        birds += 'M'+a+' '+t+'q6-2 10 3q1-6 12-8q-7 3-11 11q-4-4-11-6Z';
      }
      path(birds,ink,.85);
    }
    out.push('</svg>');
    return out.join('');
  };
})();
