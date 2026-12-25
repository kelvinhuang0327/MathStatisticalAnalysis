// BIG_LOTTO any-prize layout search. Event depends only on the 7-set D = main draw + special:
// a ticket wins iff |T & D| >= 3. Anneals on a fixed random sample of 7-sets, then counts all C(49,7) exactly.
// usage: big_k21 K cpu_seconds seed start(0=given,1=random) T_high T_low  n1 n2 ... (K*6 numbers, 1..49)
//        [--progress] [--exchange PERMILLE]
// K is 16..54. --exchange makes PERMILLE/1000 of the moves a degree-preserving exchange
// (ticket k gives number a to ticket l and takes b back); without it the run is unchanged.
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <math.h>
#include <time.h>
#include <string.h>
typedef uint64_t u64;
static u64 s[2];static inline u64 rn(){u64 a=s[0],b=s[1];s[0]=b;a^=a<<23;s[1]=a^b^(a>>17)^(b>>26);return s[1]+b;}
static double ru(){return (rn()>>11)*(1.0/9007199254740992.0);}
#define N (1<<22)
#define PC __builtin_popcountll
static u64 D[N];static uint8_t cv[N];static int *L[49],Ln[49];static u64 T[64];static int K;
static double now(){struct timespec t;clock_gettime(CLOCK_PROCESS_CPUTIME_ID,&t);return t.tv_sec+t.tv_nsec*1e-9;}
// The worker only computes. The parent owns checkpoint paths and persistence.
static void report_best(const u64 *layout, double cpu) {
    printf("best %.6f", cpu);
    for (int k = 0; k < K; ++k)
        for (int n = 0; n < 49; ++n)
            if ((layout[k] >> n) & 1) printf(" %d", n + 1);
    putchar('\n');
    fflush(stdout);
}
// Replace number a by b in ticket k; returns the change in sampled losing sets.
static long replace_delta(int k,int a,int b){u64 bb=1ULL<<b,ab=1ULL<<a,base=T[k]&~ab;long d=0;
 for(int j=0;j<Ln[a];j++){int i=L[a][j];if(cv[i]==1&&!(D[i]&bb)&&PC(base&D[i])==2)d++;}
 for(int j=0;j<Ln[b];j++){int i=L[b][j];if(cv[i]==0&&!(D[i]&ab)&&PC(base&D[i])==2)d--;}
 return d;}
static void replace_apply(int k,int a,int b){u64 bb=1ULL<<b,ab=1ULL<<a,base=T[k]&~ab;
 for(int j=0;j<Ln[a];j++){int i=L[a][j];if(!(D[i]&bb)&&PC(base&D[i])==2)cv[i]--;}
 for(int j=0;j<Ln[b];j++){int i=L[b][j];if(!(D[i]&ab)&&PC(base&D[i])==2)cv[i]++;}
 T[k]=base|bb;}
static long exact(){long lose=0;int c[5];
 for(c[0]=0;c[0]<43;c[0]++)for(c[1]=c[0]+1;c[1]<44;c[1]++)for(c[2]=c[1]+1;c[2]<45;c[2]++){u64 m3=(1ULL<<c[0])|(1ULL<<c[1])|(1ULL<<c[2]);
  int h=0;for(int k=0;k<K;k++)if((T[k]&m3)==m3){h=1;break;} if(h)continue;
  for(c[3]=c[2]+1;c[3]<46;c[3]++){u64 m4=m3|(1ULL<<c[3]);h=0;for(int k=0;k<K;k++)if(PC(T[k]&m4)>=3){h=1;break;} if(h)continue;
  for(c[4]=c[3]+1;c[4]<47;c[4]++){u64 m5=m4|(1ULL<<c[4]),kill=0,one[64];int n1=0;h=0;
   for(int k=0;k<K;k++){int p=PC(T[k]&m5);if(p>=3){h=1;break;} if(p==2)kill|=T[k];else if(p==1)one[n1++]=T[k];}
   if(h)continue;
   u64 q=(~kill)&((1ULL<<49)-1)&~((2ULL<<c[4])-1);
   while(q){u64 x=q&-q;q^=x;u64 kk=0;for(int k=0;k<n1;k++)if(one[k]&x)kk|=one[k];lose+=PC(q&~kk);}}}}
 return lose;}
int main(int ac,char**av){
 if(ac<7)return 2;
 K=atoi(av[1]);
 if(K<16 || K>54 || ac<7+6*K)return 2;
 int report=0,xpm=0;
 for(int i=7+6*K;i<ac;i++){if(strcmp(av[i],"--progress")==0)report=1;
  else if(strcmp(av[i],"--exchange")==0&&i+1<ac)xpm=atoi(av[++i]);else return 2;}
 double lim=atof(av[2]);u64 seed=atoll(av[3]);int rnd=atoi(av[4]);double Th=atof(av[5]),Tl=atof(av[6]);
 s[0]=seed*0x9E3779B97F4A7C15ULL+1;s[1]=seed^0xD1B54A32D192ED03ULL;for(int i=0;i<20;i++)rn();
 for(int k=0;k<K;k++){T[k]=0;for(int j=0;j<6;j++)T[k]|=1ULL<<(atoi(av[7+6*k+j])-1);}
 long e0=exact();if(rnd)for(int k=0;k<K;k++){T[k]=0;while(PC(T[k])<6)T[k]|=1ULL<<(rn()%49);}
 for(int i=0;i<N;i++){u64 d=0;while(PC(d)<7)d|=1ULL<<(rn()%49);D[i]=d;}
 for(int n=0;n<49;n++)L[n]=malloc(sizeof(int)*N/4);
 for(int i=0;i<N;i++){u64 d=D[i];while(d){int n=__builtin_ctzll(d);d&=d-1;L[n][Ln[n]++]=i;}}
 long cur=0;for(int i=0;i<N;i++){cv[i]=0;for(int k=0;k<K;k++)cv[i]+=PC(T[k]&D[i])>=3;cur+=!cv[i];}
 long best=cur,ev=0;u64 B[64];memcpy(B,T,sizeof B);double t0=now(),t;
 while((t=now()-t0)<lim){double temp=Th*pow(Tl/Th,t/lim);
  for(int z=0;z<8;z++){
   if(xpm&&(int)(rn()%1000)<xpm){int k=rn()%K,l=rn()%K,a,b;if(k==l)continue;
    u64 ka=T[k]&~T[l],lb=T[l]&~T[k];if(!ka||!lb)continue;
    do a=rn()%49;while(!(ka>>a&1));do b=rn()%49;while(!(lb>>b&1));ev++;
    long d=replace_delta(k,a,b);replace_apply(k,a,b);d+=replace_delta(l,b,a);
    if(d<=0||ru()<exp(-d/temp)){replace_apply(l,b,a);cur+=d;
     if(cur<best){best=cur;memcpy(B,T,sizeof B);if(report)report_best(B,now()-t0);}}
    else replace_apply(k,b,a);
    continue;}
   int k=rn()%K,a,b;do a=rn()%49;while(!(T[k]>>a&1));do b=rn()%49;while(T[k]>>b&1);
   u64 bb=1ULL<<b,ab=1ULL<<a,base=T[k]&~ab;long d=0;ev++;
   for(int j=0;j<Ln[a];j++){int i=L[a][j];if(cv[i]==1&&!(D[i]&bb)&&PC(base&D[i])==2)d++;}
   for(int j=0;j<Ln[b];j++){int i=L[b][j];if(cv[i]==0&&!(D[i]&ab)&&PC(base&D[i])==2)d--;}
   if(d<=0||ru()<exp(-d/temp)){
    for(int j=0;j<Ln[a];j++){int i=L[a][j];if(!(D[i]&bb)&&PC(base&D[i])==2)cv[i]--;}
    for(int j=0;j<Ln[b];j++){int i=L[b][j];if(!(D[i]&ab)&&PC(base&D[i])==2)cv[i]++;}
    T[k]=base|bb;cur+=d;if(cur<best){best=cur;memcpy(B,T,sizeof B);if(report)report_best(B,now()-t0);}}}}
 memcpy(T,B,sizeof B);long e1=exact();double tot=85900584.0;
 printf("K=%d start=%s seed=%s old_losing=%ld (%.4f%%) new_losing=%ld (%.4f%%) diff=%+.4fpp evals=%ld cpu=%.0f tickets=",K,rnd?"random":"current",av[3],e0,100*(1-e0/tot),e1,100*(1-e1/tot),100*(e0-e1)/tot,ev,now()-t0);
 for(int k=0;k<K;k++){for(int n=0;n<49;n++)if(T[k]>>n&1)printf("%d ",n+1);}puts("");}
